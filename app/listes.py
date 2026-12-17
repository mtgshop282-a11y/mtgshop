"""Listes paginées et agrégats sur l'ensemble des résultats filtrés."""
import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from flask import abort, g, render_template, request, url_for, Response, send_file
from sqlalchemy import func, or_, case, cast, String
from sqlalchemy.orm import joinedload, load_only
from .models import db, Produits, Factures, User, Clients, TransactionDepot, TransactionsProduit


def pagination(total):
    taille = 50 if request.args.get("taille") == "50" else 25
    pages = max(1, (total + taille - 1) // taille)
    page = min(pages, max(1, request.args.get("page", 1, type=int)))
    offset = (page - 1) * taille
    def lien(num, limite=taille):
        args = {k:v for k,v in request.args.items() if not k.startswith("_") and k not in ("endpoint","sortie")}
        args.update(page=num, taille=limite)
        return url_for(request.endpoint, **args)
    return dict(total=total, taille=taille, pages=pages, page=page, offset=offset,
                fin=min(total, offset+taille), lien=lien)


def portion(query, nav):
    return query.limit(nav["taille"]).offset(nav["offset"]).all()


def dates(query, champ, debut="filterDateStart", fin="filterDateEnd"):
    try:
        if request.args.get(debut):
            query = query.filter(champ >= date.fromisoformat(request.args[debut]))
        if request.args.get(fin):
            query = query.filter(champ < date.fromisoformat(request.args[fin])+timedelta(days=1))
    except (ValueError, OverflowError):
        abort(400, "Date incorrecte")
    return query


def exporter(titre, entetes, lignes):
    if request.args["sortie"] == "imprimer":
        return render_template("imprimer_liste.html", titre=titre, entetes=entetes, lignes=lignes)
    tampon = io.StringIO()
    writer = csv.writer(tampon, delimiter=";")
    writer.writerow(entetes)
    for ligne in lignes:
        writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in ligne])
    return Response(tampon.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=historique.csv"})


def mouvements(depot=False):
    m = TransactionDepot if depot else TransactionsProduit
    nature = m.type_transaction if depot else m.type
    a = request.args
    q = m.query
    if depot:
        q = dates(q, m.date_transaction, "dateDebut", "dateFin")
    else:
        q = dates(q, m.date_transaction)
    terme = a.get("recherche" if depot else "searchTransaction", "").strip()
    if terme:
        motif = f"%{terme}%"
        q = q.filter(or_(m.produit.has(Produits.nom.ilike(motif)),
                         m.description.ilike(motif), m.operateur.ilike(motif)))
    typ = a.get("filtreType" if depot else "filterType")
    if typ in ("entree","sortie"):
        q = q.filter(nature == typ)
    total, entrees, sorties = q.with_entities(
        func.count(m.id), func.sum(m.quantite).filter(nature == "entree"),
        func.sum(m.quantite).filter(nature == "sortie")).one()
    nav = pagination(total)
    tri = {"date_asc":m.date_transaction.asc(), "quantite_desc":m.quantite.desc(),
           "quantite_asc":m.quantite.asc()}.get(a.get("filterSort"), m.date_transaction.desc())
    q = q.options(joinedload(m.produit).load_only(Produits.nom)).order_by(tri,m.id.desc())
    if a.get("sortie") in ("csv","imprimer"):
        return exporter("Mouvements du dépôt" if depot else "Mouvements du magasin",
            ["Date","Produit","Type","Quantité","Description","Opérateur"],
            ((t.date_transaction, t.produit.nom if t.produit else "", getattr(t,nature.key),
              t.quantite,t.description,t.operateur) for t in q.yield_per(200)))
    return render_template("gestion_transactions_depot.html" if depot else "entrees_sorties.html",
        transactions=portion(q,nav), produits=Produits.query.order_by(Produits.nom).all(),
        nav=nav, nb_entrees=entrees or 0, nb_sorties=sorties or 0,
        total_entrees=entrees or 0, total_sorties=sorties or 0)


def historique(annulees):
    f = Factures
    a = request.args
    q = dates(f.query.filter(f.annulee.is_(annulees)), f.date_facture)
    client = a.get("filterClient",a.get("search","")).strip()
    if client:
        q = q.filter(f.nom_client.ilike(f"%{client}%"))
    if a.get("filterFacture"):
        q = q.filter(cast(f.id,String).contains(a["filterFacture"],autoescape=True))
    if a.get("filterVendeur"):
        q = q.filter(f.vendeur_id == a.get("filterVendeur",type=int))
    if a.get("filterPaiement"):
        q = q.filter(f.paiement_credit.is_(a["filterPaiement"]=="credit"))
    if a.get("filterLivraison"):
        q = q.filter(f.type_livraison==a["filterLivraison"])
    for key in ("filterMontantMin","filterMontantMax"):
        if a.get(key):
            try:
                val = Decimal(a[key])
                if not val.is_finite():
                    abort(400)
            except InvalidOperation:
                abort(400)
            q = q.filter(f.montant_total >= val if key.endswith("Min") else f.montant_total <= val)
    if a.get("searchGlobal"):
        mot = "%"+a["searchGlobal"].strip()+"%"
        q = q.filter(or_(f.nom_client.ilike(mot),cast(f.id,String).ilike(mot),
            cast(f.date_facture,String).ilike(mot),cast(f.montant_total,String).ilike(mot),
            f.type_livraison.ilike(mot),f.vendeur.has(or_(User.firstname.ilike(mot),User.lastname.ilike(mot),User.email.ilike(mot))),
            case((f.paiement_credit,"crédit"),else_="comptant").ilike(mot)))
    today = date.today()
    semaine = today-timedelta(days=today.weekday())
    mois = today.replace(day=1)
    sommes = [func.count(f.id),func.sum(f.montant_total),func.sum(f.montant_credit).filter(f.paiement_credit),
              func.sum(f.montant_total).filter(f.paiement_credit.is_(False))]
    for d,stop in [(today,today+timedelta(days=1)), (semaine,semaine+timedelta(days=7)),
                   (mois,(mois+timedelta(days=32)).replace(day=1))]:
        intervalle = (f.date_facture>=d) & (f.date_facture<stop)
        sommes.extend([func.count(f.id).filter(intervalle),func.sum(f.montant_total).filter(intervalle)])
    valeurs = [x or 0 for x in q.with_entities(*sommes).one()]
    total,montant,credit,comptant = valeurs[:4]
    stats = dict(zip(("ventes_ajd","total_ajd","ventes_semaine","total_semaine","ventes_mois","total_mois"),valeurs[4:]))
    stats["total_toutes"] = montant
    nav = pagination(total)
    q = q.options(joinedload(f.vendeur).load_only(User.firstname,User.email)).order_by(f.date_facture.desc(),f.id.desc())
    if a.get("sortie") in ("csv","imprimer"):
        return exporter("Factures annulées" if annulees else "Factures",
            ["N°","Client","Date","Vendeur","Montant","Versé","Crédit","Livraison"],
            ((t.id,t.nom_client,t.date_facture,t.vendeur.firstname if t.vendeur else "",t.montant_total,
              t.montant_cash,t.montant_credit,t.type_livraison) for t in q.yield_per(200)))
    return render_template("factures.html",factures=portion(q,nav),nav=nav,stats=stats,
        total_factures=total,total_montant=montant,total_credit=credit,total_comptant=comptant,
        search_term=client,annulees_page=annulees,
        produits=Produits.query.options(load_only(Produits.nom,Produits.prix,Produits.quantite,Produits.quantite_depot)).order_by(Produits.nom).all(),
        vendeurs=User.query.options(load_only(User.firstname,User.lastname)).filter(
            User.id.in_(db.select(f.vendeur_id))).order_by(User.firstname).all())


def credits():
    f = Factures
    terme = request.args.get("search","").strip()
    q = f.query.filter(f.montant_credit>0,f.annulee.is_not(True))
    if terme:
        motif = f"%{terme}%"
        q = q.filter(or_(f.client.has(Clients.nom.ilike(motif)),
                         (f.client_id.is_(None) & f.nom_client.ilike(motif))))
    fmt = request.args.get("format")
    if fmt in ("pdf", "xlsx"):
        from .rapports import exporter_excel, exporter_pdf
        lignes = [(f.id, f.client.nom if f.client else f.nom_client, f.date_facture,
                   f.montant_total, f.montant_cash, f.montant_credit)
                  for f in q.options(joinedload(Factures.client).load_only(Clients.nom))
                            .order_by(Factures.date_facture, Factures.id)]
        sections = [("Crédits", ("N°", "Client", "Date", "Total", "Payé", "Solde"), lignes)]
        produire = exporter_pdf if fmt == "pdf" else exporter_excel
        return send_file(produire(g.site.nom+" · Factures à crédit", sections),
                         as_attachment=True, download_name="credits."+fmt, max_age=0)
    cle = func.coalesce(cast(f.client_id,String),"nom-"+func.lower(func.trim(f.nom_client)))
    total,solde,clients = q.with_entities(func.count(f.id),func.sum(f.montant_credit),func.count(func.distinct(cle))).one()
    nav = pagination(total)
    # Solde du client entier, même si ses factures s'étendent sur plusieurs pages.
    montant = func.sum(f.montant_credit).over(partition_by=cle)
    q = q.options(joinedload(f.client).load_only(Clients.nom)).add_columns(cle,montant,
        func.count(f.id).over(partition_by=cle),func.min(f.date_facture).over(partition_by=cle),
        func.max(f.date_facture).over(partition_by=cle)).order_by(montant.desc(),cle,f.date_facture,f.id)
    groupes = {}
    for facture,key,dette,n,debut,fin in portion(q,nav):
        client = groupes.setdefault(key,dict(client_id=facture.client_id,
            client_name=facture.client.nom if facture.client else facture.nom_client,
            invoices_count=n,total_credit=dette,earliest_date=debut,latest_date=fin,factures=[]))
        client["factures"].append(facture)
    return render_template("factures_credit.html",client_groups=list(groupes.values()),nav=nav,
        total_credit=solde or 0,total_factures=total,total_clients=clients,search_term=terme,now=datetime.now())
