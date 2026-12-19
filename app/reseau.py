"""Contexte d'exploitation, appareils et administration des points de vente."""
import re
from datetime import date, timedelta
from functools import wraps
from flask import (Blueprint, abort, flash, g, has_request_context, jsonify, redirect,
                   render_template, request, session, url_for)
from flask_login import current_user, login_required, logout_user
from sqlalchemy import event, select, func, case, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, with_loader_criteria
from .models import (db, Boutique, Locale, User, Affectation, Appareil, Evenement,
                     Produits, TransactionsProduit, Factures, Caisse, Ventes, Depenses,
                     Panier, cle_unique)
from .rapports import minuit_utc

reseau = Blueprint('reseau', __name__)
DROITS = {
    "gestion_ventes":"Vendre et encaisser", "voir_historique_vente":"Historique des ventes",
    "gestion_produits":"Gérer le catalogue et le magasin", "gestion_depot":"Gérer le dépôt",
    "voir_stock_boutique":"Voir le magasin", "voir_stock_depot":"Voir le dépôt",
    "voir_stock_globale":"Stock global", "gestion_caise":"Toutes les caisses de la boutique", "gestion_banque":"Banque de la boutique",
    "gestion_depenses_ordinaires":"Dépenses", "gestion_depenses_recurrentes":"Dépenses récurrentes",
    "voir_benefice":"Résultats", "gestion_livraisons":"Livraisons",
    "gestion_transactions_stock_boutique":"Mouvements magasin"
}


@event.listens_for(Session, "do_orm_execute")
def isoler(requete):
    # Les rapports consolidés utilisent explicitement les tables SQL, jamais une
    # modification temporaire du site actif de la session.
    if has_request_context() and requete.is_orm_statement and (requete.is_select or requete.is_update or requete.is_delete):
        site = getattr(g, "site_id", None)
        if site is not None:
            requete.statement = requete.statement.options(with_loader_criteria(
                Locale, lambda modele: modele.boutique_id == site, include_aliases=True))


def noter(action, site=None):
    db.session.add(Evenement(boutique_id=site or g.site_id, auteur=current_user.email,
                             action=action[:250], appareil=session.get("poste")))


@event.listens_for(Session, "before_flush")
def affecter(unite, contexte, objets):
    if not has_request_context() or not getattr(g, "site_id", None):
        return
    for objet in list(unite.new) + list(unite.dirty) + list(unite.deleted):
        if isinstance(objet, Locale):
            if objet in unite.new:
                objet.boutique_id = g.site_id
            elif objet.boutique_id != g.site_id:
                raise ValueError("Cette écriture appartient à une autre boutique.")
        if isinstance(objet, (Locale, User)) and not isinstance(objet, Panier):
            if objet in unite.dirty and not unite.is_modified(objet, include_collections=False):
                continue
            action = "Création" if objet in unite.new else "Suppression" if objet in unite.deleted else "Modification"
            ident = objet.id or getattr(objet, "nom", None) or getattr(objet, "email", "")
            details = ""
            if objet in unite.dirty:
                champs = [c.key for c in inspect(objet).attrs if c.history.has_changes()]
                details = " · " + ", ".join(champs)
            elif hasattr(objet, "produit_id"):
                details = f" · article {objet.produit_id}"
            elif hasattr(objet, "facture_id") and objet.facture_id:
                details = f" · facture {objet.facture_id}"
            noter(f"{action} · {objet.__tablename__} {ident}{details}")


def connecter(utilisateur):
    session.pop("site", None)
    poste = Appareil(utilisateur_id=utilisateur.id, nom=str(request.user_agent)[:200] or "Navigateur")
    db.session.add(poste)
    db.session.flush()
    session["poste"] = poste.id
    session["site"] = utilisateur.boutique_id
    noter("Connexion", utilisateur.boutique_id)
    db.session.commit()


def fermer():
    if getattr(g, "poste", None):
        noter("Déconnexion")
        g.poste.revoque = True
        db.session.commit()
    session.pop("site", None)
    session.pop("poste", None)


def choisir_site():
    if request.endpoint in ("static", "routes.service_worker", "routes.sante"):
        return
    if not current_user.is_authenticated:
        return
    if "poste" in session:
        poste = Appareil.query.filter_by(id=session["poste"], utilisateur_id=current_user.id,
                                         revoque=False).first()
        if not poste:
            logout_user()
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify(message="Session révoquée."), 401
            return redirect(url_for("routes.login"))
        g.poste = poste
    else:
        # Ancienne session signée, avant l'introduction du registre des appareils.
        connecter(current_user)
        g.poste = db.session.get(Appareil, session["poste"])
    sites = Boutique.query.order_by(Boutique.nom)
    acces = {}
    if current_user.is_admin_boutique():
        # Même une ancienne affectation ne doit pas étendre les droits locaux.
        g.sites = {s.id:s for s in sites.filter_by(id=current_user.boutique_id)}
    elif not current_user.is_admin():
        lignes = sites.add_columns(Affectation.droits).outerjoin(
            Affectation, (Affectation.boutique_id == Boutique.id) &
            (Affectation.utilisateur_id == current_user.id)
        ).filter((Boutique.id == current_user.boutique_id) |
                 Affectation.utilisateur_id.isnot(None)).all()
        acces = {site.id: droits for site, droits in lignes}
        g.sites = {site.id: site for site, droits in lignes}
    else:
        g.sites = {s.id:s for s in sites}
    g.site_id = session.get("site", current_user.boutique_id)
    if g.site_id not in g.sites:
        g.site_id = session["site"] = current_user.boutique_id
    if g.site_id not in g.sites:
        abort(403)
    g.site = g.sites[g.site_id]
    if g.site_id != current_user.boutique_id and not current_user.is_admin():
        current_user._droits_locaux = acces[g.site_id]
    g.contexte = current_user.identite + "." + g.site.cle
    contexte = request.headers.get("X-Contexte") or request.form.get("_contexte")
    if contexte and contexte != g.contexte:
        return jsonify(message="Compte ou boutique modifié. Rechargez la page."), 409
    if (len(g.sites) > 1 or session.get("site_change")) and request.method not in ("GET","HEAD","OPTIONS") and not contexte:
        return jsonify(message="Rechargez la page pour confirmer la boutique."), 409


def administrateur(f):
    @wraps(f)
    @login_required
    def verifier(*args, **kwargs):
        if not current_user.is_admin():
            abort(403)
        return f(*args, **kwargs)
    return verifier


def retour():
    return redirect(url_for("reseau.boutiques"), 303)


@reseau.post("/boutiques/choisir")
@login_required
def choisir():
    site = request.form.get("site", type=int)
    if site not in g.sites:
        abort(403)
    session["site"] = site
    session["site_change"] = True
    noter("Ouverture de la boutique", site)
    db.session.commit()
    if current_user.is_admin() and request.form.get("action") == "coordonnees":
        return redirect(url_for("reseau.boutiques", _anchor="coordonnees"), 303)
    return redirect("/", 303)


def total_reseau(debut, fin):
    # Seul le gestionnaire global peut appeler cette vue.
    def sommes(table, valeur, *filtres):
        stmt = select(table.c.boutique_id, func.sum(valeur)).where(*filtres).group_by(table.c.boutique_id)
        return dict(db.session.execute(stmt).all())
    p, f, c, v, d = (m.__table__ for m in (Produits, Factures, Caisse, Ventes, Depenses))
    bornes = [f.c.annulee.is_not(True), f.c.date_facture >= debut, f.c.date_facture < fin]
    ca = sommes(f, f.c.montant_total, *bornes)
    cout = sommes(v, v.c.quantite * func.coalesce(v.c.prix_achat_unitaire, p.c.prix_achat),
                  v.c.facture_id == f.c.id, v.c.produit_id == p.c.id, *bornes)
    depenses = sommes(d, d.c.montant, d.c.date_depense >= debut, d.c.date_depense < fin)
    reste = sommes(f, f.c.montant_credit, f.c.annulee.is_not(True))
    caisse = sommes(c, case((c.c.type_transaction == "entree", c.c.montant), else_=-c.c.montant))
    magasin = sommes(p, p.c.quantite)
    depot = sommes(p, p.c.quantite_depot)
    return [(s, magasin.get(i) or 0, depot.get(i) or 0, ca.get(i,0),
             ca.get(i,0)-cout.get(i,0)-depenses.get(i,0), reste.get(i) or 0, caisse.get(i,0))
            for i,s in g.sites.items()]


@reseau.get("/boutiques")
@administrateur
def boutiques():
    try:
        debut = date.fromisoformat(request.args.get("debut",date.today().replace(day=1).isoformat()))
        fin = date.fromisoformat(request.args.get("fin",date.today().isoformat()))
        if not 1970 <= debut.year or fin < debut or fin.year >= 9999:
            abort(400)
        lignes = total_reseau(minuit_utc(debut), minuit_utc(fin+timedelta(days=1)))
    except (ValueError,OverflowError):
        abort(400)
    return render_template("boutiques.html", lignes=lignes, debut=debut, fin=fin,
        totaux=[sum(col) for col in list(zip(*lignes))[1:]],
        utilisateurs={u.id:u for u in User.query.order_by(User.email)},
        produits=Produits.query.order_by(Produits.nom).all(), droits=DROITS,
        acces=Affectation.query.all(), appareils=Appareil.query.filter_by(revoque=False).order_by(Appareil.connexion.desc()).all(),
        journal=Evenement.query.order_by(Evenement.id.desc()).limit(100).all())


def coordonnees():
    champs = {"nom": ("Nom de la boutique", 100), "adresse": ("Adresse", 160),
              "numero_impot": ("Numéro d’impôt", 64), "telephone": ("Téléphone", 64)}
    valeurs = {}
    for champ, (libelle, limite) in champs.items():
        valeur = request.form.get(champ, "").strip()
        if not valeur or len(valeur) > limite or not valeur.isprintable():
            raise ValueError(f"{libelle} obligatoire, dans la limite de {limite} caractères.")
        valeurs[champ] = valeur
    if not any(c.isalnum() for c in valeurs["numero_impot"]):
        raise ValueError("Le numéro d’impôt doit contenir des lettres ou des chiffres.")
    for numero in valeurs["telephone"].split("/"):
        if not re.fullmatch(r"[+]?[0-9 ().-]+", numero.strip()) or sum(c.isdigit() for c in numero) < 6:
            raise ValueError("Téléphone invalide. Utilisez au moins six chiffres par numéro et séparez les numéros par /.")
    return valeurs


@reseau.post("/boutiques/identite")
@administrateur
def identite():
    try:
        valeurs = coordonnees()
    except ValueError as erreur:
        flash(str(erreur), "danger")
        return boutiques(), 400
    ancien = g.site.nom
    for champ, valeur in valeurs.items():
        setattr(g.site, champ, valeur)
    try:
        noter(f"Coordonnées · {ancien} → {g.site.nom}")
        db.session.commit()
        flash("Coordonnées enregistrées.", "success")
    except IntegrityError:
        db.session.rollback()
        flash("Cette boutique existe déjà.", "danger")
    return retour()


def fiche(p, site):
    return dict(boutique_id=site, reference=p.reference, nom=p.nom, description=p.description,
                prix=p.prix, prix_achat=p.prix_achat, code_barres=p.code_barres,
                seuil=p.seuil, quantite=0, quantite_depot=0, en_route=0)


@reseau.post("/boutiques/creer")
@administrateur
def creer():
    try:
        site = Boutique(**coordonnees())
    except ValueError as erreur:
        flash(str(erreur), "danger")
        return boutiques(), 400
    try:
        db.session.add(site)
        db.session.flush()
        if request.form.get("copier"):
            articles = [fiche(p, site.id) for p in Produits.query.all()]
            if articles:
                db.session.connection().execute(Produits.__table__.insert(), articles)
        noter("Création de la boutique " + site.nom, site.id)
        db.session.commit()
        flash("Boutique créée avec un stock initial nul.", "success")
    except IntegrityError:
        db.session.rollback()
        flash("Nom de boutique ou référence déjà utilisé.", "danger")
    return retour()


@reseau.post("/boutiques/acces")
@administrateur
def affecter_utilisateur():
    site = request.form.get("site", type=int)
    user = User.query.filter_by(id=request.form.get("utilisateur", type=int)).with_for_update().first_or_404()
    if site not in g.sites or user.is_admin():
        abort(400)
    acces = db.session.get(Affectation, (user.id,site))
    choix = request.form.get("choix")
    if user.is_admin_boutique() and choix == "secondaire":
        flash("Un administrateur de boutique ne peut être affecté qu’à un seul site.", "warning")
        return retour()
    if choix == "principal":
        if acces:
            db.session.delete(acces)
        user.boutique_id = site
    elif site == user.boutique_id:
        flash("Pour le site principal, modifiez les droits dans Utilisateurs.", "warning")
        return retour()
    elif choix == "retirer" and acces:
        db.session.delete(acces)
    elif choix == "secondaire":
        droits = sorted(set(request.form.getlist("droits")) & DROITS.keys())
        if not droits:
            flash("Sélectionnez au moins un droit.", "warning")
            return retour()
        if not acces:
            acces = Affectation(utilisateur_id=user.id, boutique_id=site)
            db.session.add(acces)
        acces.droits = droits
    else:
        abort(400)
    Appareil.query.filter_by(utilisateur_id=user.id).update({"revoque":True})
    noter(f"Accès {choix} · {user.email}", site)
    db.session.commit()
    flash("Affectation enregistrée. L’employé devra se reconnecter.", "success")
    return retour()


@reseau.post("/boutiques/revoquer")
@administrateur
def revoquer():
    poste = Appareil.query.get_or_404(request.form.get("poste"))
    poste.revoque = True
    noter(f"Révocation du poste {poste.id[:8]}")
    db.session.commit()
    return retour()


@reseau.post("/boutiques/transferer")
@administrateur
def transferer():
    dest = request.form.get("site", type=int)
    n = request.form.get("quantite", type=int)
    if dest not in g.sites or dest == g.site_id or not n or not 0 < n <= 2147483647:
        abort(400)
    p = Produits.query.filter_by(id=request.form.get("produit", type=int)).with_for_update().first_or_404()
    if p.quantite < n:
        flash("Quantité insuffisante dans le magasin de départ.", "danger")
        return retour()
    table = Produits.__table__
    conn = db.session.connection()
    try:
        ident = conn.execute(select(table.c.id).where(table.c.boutique_id==dest,
                            table.c.reference==p.reference).with_for_update()).scalar()
        if ident is None:
            conflit = conn.execute(select(table.c.id).where(table.c.boutique_id==dest,
                       func.lower(table.c.nom)==p.nom.lower())).first()
            if conflit:
                flash("Même nom mais références différentes. Vérifiez le catalogue de destination.", "danger")
                return retour()
            ident = conn.execute(table.insert().values(**fiche(p,dest))).inserted_primary_key[0]
        p.quantite -= n
        conn.execute(table.update().where(table.c.id==ident, table.c.boutique_id==dest).values(
                     quantite=table.c.quantite+n))
        libelle = f"Transfert {cle_unique()[:10]} · {g.site.nom} → {g.sites[dest].nom} · {n} × {p.nom}"
        db.session.add(TransactionsProduit(produit_id=p.id,type="sortie",quantite=n,description=libelle))
        conn.execute(TransactionsProduit.__table__.insert().values(boutique_id=dest,produit_id=ident,
                     type="entree",quantite=n,description=libelle,operateur=current_user.email))
        noter(libelle)
        db.session.commit()
        flash(libelle, "success")
    except IntegrityError:
        db.session.rollback()
        flash("Référence ou code-barres incompatible. Aucun transfert effectué.", "danger")
    return retour()

