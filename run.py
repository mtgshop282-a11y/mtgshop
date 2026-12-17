"""Simulation locale par défaut. Option Neon limitée à une base de test vide."""
import uuid
import os,sys,time,tempfile,secrets,socket,subprocess,threading,select,json,logging,gzip
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import contextmanager
from urllib.parse import urlparse
from sqlalchemy import text,event
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))
from app import db,create_app,bcrypt
from app.models import User,Produits,Clients,Boutique
from app.reseau import DROITS
logging.disable(logging.INFO)
stats=Counter()
times=defaultdict(list)
lock=threading.Lock()
slots=threading.BoundedSemaphore(4)
def simuler(uri,jour=100,neon=False):
    cible=urlparse(uri)
    if neon:
        if (cible.hostname not in (NEON_TEST, NEON_TEST.replace(".", "-pooler.", 1))
                or cible.path != "/" + BASE_TEST or "sslmode=require" not in cible.query):
            raise ValueError("Seule la base de simulation est autorisee")
        import psycopg2
        from contextlib import closing
        with closing(psycopg2.connect(uri,connect_timeout=15)) as conn, conn.cursor() as cur:
            cur.execute("select current_database(), count(*) from pg_stat_user_tables")
            if cur.fetchone() != (BASE_TEST,0):
                raise ValueError("Base de test non vide")
        print("Base de test vide confirmee",flush=True)
    elif cible.hostname!='127.0.0.1' or cible.username!='essai' or cible.path!='/postgres':
        raise ValueError("Seule l'instance locale temporaire est acceptée.")
    os.environ.update(FLASK_ENV='test',RENDER='false',DATABASE_URL=uri,SECRET_KEY=secrets.token_hex(32))
    app=create_app()
    app.testing=True
    mot=secrets.token_hex(12)
    with app.app_context():
        moteur=db.engine
        assert not User.query.count() and not Produits.query.count() and Boutique.query.count()==1
        db.session.add_all([Boutique(nom='Nord'),Boutique(nom='Sud')])
        db.session.flush()
        h=bcrypt.generate_password_hash(mot).decode()
        for b in range(3):
            for j in range(3):
                db.session.add(User(boutique_id=b+1,email=f'v{3*b+j}@example.invalid',firstname=f'Vendeur {j}',role='vendeur',permissions=list(DROITS),password=h))
            for j in range(58):
                db.session.add(Produits(boutique_id=b+1,nom=f'Produit test {j:03}',prix=10,prix_achat=6,quantite=50,quantite_depot=30,code_barres=f'{b}{j:04}'))
            db.session.add(Clients(boutique_id=b+1,nom=f'Client {b}'))
        db.session.add(User(email='admin@example.invalid',role='admin',password=h))
        db.session.commit()
        def taille():
            return db.session.execute(text("select sum(pg_total_relation_size(relid)) from pg_stat_user_tables")).scalar()
        avant=int(taille())
        db.session.remove()
    @event.listens_for(moteur,'before_cursor_execute')
    def compter(*args):
        with lock: stats['sql']+=1
    service=defaultdict(list)
    parcours=[]
    class Poste:
        def __init__(self,i):
            self.i=i
            self.c=app.test_client()
            self.b=i//3 if i<9 else 0
            self.headers={}
            r=self.req('login','/login',form=dict(email=(f'v{i}' if i<9 else 'admin')+'@example.invalid',password=mot))
            assert r.status_code==302 and r.location=='/',r.location
            import re
            page=self.req('accueil','/')
            self.headers={'X-Contexte':re.search('name="mkm-contexte" content="([^"]+)"',page.text).group(1)}
            self.req('ventes','/ventes')
        def req(self,k,path,form=None,obj=None,method=None):
            t=time.perf_counter()
            from sqlalchemy.exc import OperationalError
            from psycopg2 import OperationalError as PGError
            tentative=0
            while True:
                try:
                    with slots:
                        entree=time.perf_counter()
                        r=self.c.open(path,method=method or ('POST' if form is not None or obj is not None else 'GET'),headers=self.headers,json=obj,data=form)
                        sortie=time.perf_counter()
                    break
                except (OperationalError,PGError):
                    if not neon or tentative>=5:
                        raise
                    tentative+=1
                    print("Connexion interrompue",self.i,k,tentative,flush=True)
                    if form is not None or obj is not None or method:
                        # Verifier la transaction en base avant toute reprise.
                        raise
                    time.sleep(tentative*2)
            with lock:
                if neon:
                    with (ROOT/'dist'/'mesures-neon.jsonl').open('a') as journal:
                        print(json.dumps([self.i,k,entree-t,sortie-entree,time.time(),r.status_code]),file=journal)
                service[k].append(sortie-entree)
                times[k].append(time.perf_counter()-t)
                stats['http_octets']+=len(r.data)
                stats['gzip_estime']+=len(gzip.compress(r.data,compresslevel=1))
                stats['http']+=1
                if k=="alertes" and len(times[k])%180==0:
                    print(len(times[k]),"alertes",flush=True)
            if r.status_code not in (200,302,303) or (r.is_json and r.json.get('success') is False):
                raise RuntimeError((k,r.status_code,r.text[:250]))
            return r
        def vente(self,n):
            depart=time.perf_counter()
            b=self.b
            code=f'{b}{(n*7)%58:04}'
            self.req('recherche','/api/produits/search?code='+code)
            for j in range(2):
                self.req('panier','/api/panier/ajouter',obj=dict(code_barres=f'{b}{(n*7+j)%58:04}'))
            credit=n%10<3
            depot=n%5==0
            data=dict(client_id=b+1,paiement_type='credit',montant_cash=5) if credit else {}
            if depot:data.update(type_livraison='depot',lieu_retrait='depot')
            self.headers["Idempotency-Key"]=str(uuid.uuid4())
            r=self.req('encaissement' ,'/api/ventes/finaliser',obj=data).json
            self.headers.pop("Idempotency-Key")
            f=r['facture']['id']
            assert float(r['facture']['montant_total'])==20
            self.req('facture',f'/factures/{f}')
            with lock:
                parcours.append(time.perf_counter()-depart)
                if len(parcours)%15==0:
                    print(len(parcours),"ventes",round(time.perf_counter()-debut),"s",flush=True)
            if depot:
                ident=r['livraison_info']['id']
                for statut in ('en_preparation','livree'):
                    self.req('livraison',f'/api/livraisons/statut/{ident}',obj=dict(statut=statut),method='PUT')
            if credit:
                self.req('reglement','/marquer_facture_payee',form=dict(facture_id=f,montant_paye=5,mode_paiement='cash'))
                if n%10!=2:
                    self.req('reglement','/marquer_facture_payee',form=dict(facture_id=f,montant_paye=10,mode_paiement='cash'))
            if n%10==4:
                self.req('stock','/stock_global')
                self.req('credits','/factures_credit')
            if n%20==5:
                self.req('depense','/ajouter_depense',form=dict(description='Transport test',montant=2,categorie='Transport',compte='caisse'))
            if n%10==9:self.req('historique','/factures')
    stats.clear()
    debut=time.perf_counter()
    print('Début des opérations',flush=True)
    with ThreadPoolExecutor(9) as pool:
        postes=list(pool.map(Poste,range(9)))
        for b in range(3):
            poste=postes[3*b]
            for n in range(2):
                code=f'{b}AJ{n}'
                poste.req('creation','/ajouter_produit',form=dict(nom=f'Nouveau {n}',prix=10,prix_achat=6,code_barres=code,seuil=2))
                pid=poste.req('recherche','/api/produits/search?code='+code).json['produits'][0]['id']
                poste.req('entree','/ajouter_transaction',form=dict(produit_id=pid,type='entree',quantite=40))
                poste.req('entree_depot','/ajouter_transaction_depot',form=dict(produit_id=pid,type_transaction='entree',quantite=20))
                poste.req('transfert','/inventaire',form=dict(produit_id=pid,magasin=40,depot=20,operation='vers_magasin',quantite=5))
        print('Produits et réapprovisionnements terminés',flush=True)
        def boucle(poste):
            for n in range(poste.i%3,jour,3):
                poste.vente(n)
            for _ in range(120 if jour==100 else 1):
                poste.req('alertes','/api/alertes')
        list(pool.map(boucle,postes))
    admin=Poste(9)
    for chemin in ['/boutiques','/finance/rapports','/finance/rapports?format=xlsx','/stock_global','/factures']:
        admin.req('administration',chemin)
    bilan=dict(stats)
    def mesures(v):
        return [round(sorted(v)[int(q*len(v))]*1000) for q in (.5,.95)]
    bilan["service_ms_p50_p95"]={k:mesures(v) for k,v in service.items()}
    bilan["parcours_ms_p50_p95"]=mesures(parcours)
    bilan["avec_attente_ms_p50_p95"]={k:mesures(v) for k,v in times.items()}
    bilan['secondes']=round(time.perf_counter()-debut,2)
    bilan['requêtes']={k:len(v) for k,v in times.items()}
    bilan['p95_ms']={k:round(sorted(v)[int(.95*len(v))]*1000) for k,v in times.items()}
    with app.app_context():
        bilan['croissance_octets']=int(taille())-avant
        bilan['sites']=[]
        for b in range(1,4):
            def val(s):
                return int(db.session.execute(text(s+' where boutique_id=:b'),dict(b=b)).scalar() or 0)
            indicateurs={'tickets':'count(*) from factures','vendeurs':'count(distinct vendeur_id) from factures','articles':'sum(quantite) from ventes','CA':'sum(montant_total) from factures','credit':'sum(montant_credit) from factures','paiements':'sum(montant) from paiements','livrees':"count(*) filter(where statut='livree') from livraison_depot",'produits':'count(*) from produits','magasin':'sum(quantite) from produits','depot':'sum(quantite_depot) from produits','depenses':'sum(montant) from depenses','caisse':"sum(case when type_transaction='entree' then montant else -montant end) from caisse"}
            bilan['sites'].append({k:val('select '+s) for k,s in indicateurs.items()})
        db.session.remove()
        moteur.dispose()
    print(json.dumps(bilan,ensure_ascii=False,indent=2),flush=True)
    if jour==100:
        for site in bilan['sites']:
            # Paiements inclut les 30 acomptes de 5 et les 350 de remboursements.
            assert site==dict(tickets=100,vendeurs=3,articles=200,CA=2000,credit=100,paiements=500,livrees=20,produits=60,magasin=2830,depot=1730,depenses=10,caisse=1890),site
    if jour==100 and '--historique' in sys.argv:
        # Scénario indépendant : effet du volume sur les listes, sans recréer
        # les écritures financières ni les mouvements des journées fictives.
        bilan['historique']={}
        with app.app_context():
            for jours in [1,15,30]:
                if jours!=1:
                    with moteur.begin() as c:
                        c.execute(text("""insert into factures
                            (client_id,nom_client,montant_total,date_facture,paiement_credit,
                             montant_cash,montant_credit,a_ete_en_credit,type_livraison,
                             lieu_retrait,annulee,vendeur_id,boutique_id)
                            select client_id,nom_client,montant_total,date_facture-j*interval '1 day',
                             paiement_credit,montant_cash,montant_credit,a_ete_en_credit,type_livraison,
                             lieu_retrait,annulee,vendeur_id,boutique_id from factures
                             cross join generate_series(:premier,:dernier) j where id in (select id from factures order by id limit 300)"""),
                             dict(premier=1 if jours==15 else 15,dernier=jours-1))
                for path in ['/factures','/factures_credit']:
                    stats.clear()
                    admin.req('lecture',path)
                    db.session.remove()
                    bilan['historique'][f'{jours}{path}']=dict(stats)
                    print(jours,path,dict(stats),flush=True)
            moteur.dispose()
    return bilan


from flask import Flask, request, abort
app=Flask(__name__)
NEON_TEST='ep-odd-water-bh6or2wm.c-10.eu-central-1.aws.neon.tech'
BASE_TEST='simulation_francfort_300'
etat={'phase':'initialisation'}
secret=os.environ['SECRET_KEY']
@app.get('/sante')
def sante():
    return 'ok'
@app.get('/mesure')
def mesure():
    if not secrets.compare_digest(request.headers.get('Authorization',''),'Bearer '+secret):
        abort(404)
    return {**etat,'ventes':len(times['encaissement'])}
def lancer():
    try:
        (ROOT/'dist').mkdir(exist_ok=True)
        sys.argv.append('--historique')
        resultat=simuler(os.environ['DATABASE_URL'],neon=True)
        etat.update(phase='termine',resultat=resultat)
    except Exception as exc:
        etat.update(phase='erreur',type=type(exc).__name__)
        import traceback
        traceback.print_exc()
threading.Thread(target=lancer,daemon=True).start()
