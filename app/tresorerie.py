"""Journaux des espèces et de la banque. Les montants restent en Decimal."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from flask import abort, g, request
from flask_login import current_user
from sqlalchemy import case, func, select, text

from .models import db, Caisse, CompteBancaire, User, Boutique, Affectation
from . import listes


def verrouiller(banque=False):
    """Sérialiser les sorties et virements, même si le journal est encore vide."""
    if db.engine.dialect.name == "postgresql":
        # Ordre unique pour les opérations qui concernent les deux comptes.
        if banque:
            db.session.execute(text("SELECT pg_advisory_xact_lock(715026, 0)"))
        db.session.execute(text("SELECT pg_advisory_xact_lock(715026, :site)"), {"site":g.site_id})
    elif db.engine.dialect.name == "sqlite":
        connexion = db.session.connection()
        if not connexion.connection.driver_connection.in_transaction:
            connexion.exec_driver_sql("BEGIN IMMEDIATE")


def acces_caisse():
    if not (current_user.has_permission("gestion_caise") or current_user.has_permission("gestion_ventes")):
        abort(403)


def titulaire(args):
    acces_caisse()
    gestion = current_user.has_permission("gestion_caise")
    valeur = args.get("vendeur", "0" if gestion else str(current_user.id))
    if not valeur.isdecimal() or len(valeur) > 10 or int(valeur) > 2147483647:
        abort(400)
    ident = int(valeur) or None
    if not gestion and ident != current_user.id:
        abort(403)
    if ident and ident != current_user.id:
        # Les anciens vendeurs restent visibles si leur journal existe dans cette boutique.
        if not vendeurs().filter(User.id == ident).first():
            abort(404)
    return ident


def vendeurs():
    return User.query.filter(
        (User.boutique_id == g.site_id) | (User.id == current_user.id) |
        User.id.in_(select(Affectation.utilisateur_id).where(Affectation.boutique_id == g.site_id)) |
        User.id.in_(select(Caisse.vendeur_id).where(Caisse.boutique_id == g.site_id,
                                                   Caisse.vendeur_id.isnot(None))))


def variation(c):
    return case((c.type_transaction.in_(("entree", "depot")), c.montant), else_=-c.montant)


def disponible_banque():
    """Contrôle interne des remboursements, sans communiquer le solde aux vendeurs."""
    c = CompteBancaire.__table__.c
    return db.session.execute(select(func.coalesce(func.sum(variation(c)), 0))).scalar_one()


def solde(modele, vendeur=None, centrale=False):
    if centrale:
        if not current_user.is_admin() or modele is not CompteBancaire:
            abort(403)
        c = CompteBancaire.__table__.c
        return db.session.execute(select(func.coalesce(func.sum(variation(c)), 0),
                                         func.coalesce(func.max(c.id), 0))).one()
    q = modele.query.filter_by(boutique_id=g.site_id)
    if modele is Caisse:
        q = q.filter_by(vendeur_id=vendeur)
    return q.with_entities(func.coalesce(func.sum(variation(modele)), 0),
                           func.coalesce(func.max(modele.id), 0)).one()


def mouvement(modele, sens, montant, motif, vendeur=None, facture=None, reference=None, instant=None):
    if montant <= 0 or not motif.strip() or len(motif) > 200:
        raise ValueError("Montant positif et motif de 1 à 200 caractères requis.")
    e = modele(type_transaction=sens, montant=montant, description=motif.strip(),
               facture_id=facture, reference=reference, operateur=current_user.email,
               date_transaction=instant or datetime.now())
    if modele is Caisse:
        e.vendeur_id = vendeur
    db.session.add(e)
    return e


def transfert(sens, montant, vendeur, numero, banque=None, principale=None):
    if montant <= 0:
        raise ValueError("Le montant doit être positif.")
    bancaire = sens in ("vers_banque", "vers_caisse")
    if bancaire:
        if vendeur or not (current_user.has_permission("gestion_caise") and
                          current_user.has_permission("gestion_banque")):
            abort(403)
        if sens == "vers_caisse" and not current_user.is_admin():
            abort(403)
    elif not vendeur or sens not in ("remise", "avance"):
        raise ValueError("Choisissez une caisse individuelle.")
    elif sens == "avance" and not current_user.has_permission("gestion_caise"):
        abort(403)
    verrouiller(bancaire)
    cash, version = solde(Caisse, vendeur)
    if version != numero:
        raise ValueError("La caisse a changé. Vérifiez son solde.")
    if bancaire:
        autre, version = solde(CompteBancaire, centrale=current_user.is_admin())
        if version != banque:
            raise ValueError("Le journal bancaire a changé. Actualisez la page.")
    elif sens == "avance":
        autre, version = solde(Caisse)
        if version != principale:
            raise ValueError("La caisse principale a changé. Actualisez la page.")
    sortant = sens in ("remise", "vers_banque")
    if montant > (cash if sortant else autre):
        raise ValueError("Solde insuffisant sur le compte de départ.")
    libelle = {"vers_banque":"Versement à la banque centrale", "vers_caisse":"Retrait de la banque centrale",
               "remise":f"Remise du vendeur n° {vendeur}", "avance":f"Fonds de caisse du vendeur n° {vendeur}"}[sens]
    ref, instant = ("B" if bancaire else "C") + uuid4().hex[:31], datetime.now()
    mouvement(Caisse, "sortie" if sortant else "entree", montant, libelle, vendeur,
              reference=ref, instant=instant)
    mouvement(CompteBancaire if bancaire else Caisse,
              ("depot" if sortant else "retrait") if bancaire else ("entree" if sortant else "sortie"),
              montant, libelle, reference=ref, instant=instant)
    return ref


def rembourser(montant, motif, facture_id):
    """Rendre les espèces sur les caisses d'encaissement puis la principale après remise."""
    verrouiller()
    nets = Caisse.query.filter_by(facture_id=facture_id).with_entities(
        Caisse.vendeur_id, func.sum(variation(Caisse))).group_by(Caisse.vendeur_id).order_by(
        Caisse.vendeur_id).all()
    for vendeur, net in nets:
        if not vendeur or net <= 0 or montant <= 0:
            continue
        part = min(montant, net, solde(Caisse, vendeur)[0])
        if part > 0:
            mouvement(Caisse, "sortie", part, motif, vendeur, facture_id)
            montant -= part
    if montant > 0:
        if montant > solde(Caisse)[0]:
            raise ValueError("Fonds insuffisants pour rembourser. Approvisionnez la caisse principale.")
        mouvement(Caisse, "sortie", montant, motif, facture=facture_id)


def journal(bancaire=False):
    """Une agrégation et une page de mouvements. La banque globale est réservée au réseau."""
    gestion = current_user.has_permission("gestion_caise")
    centrale = bancaire and current_user.is_admin()
    vendeur = None if bancaire else titulaire(request.args)
    table = (CompteBancaire if bancaire else Caisse).__table__
    c = table.c
    conditions = [] if centrale else [c.boutique_id == g.site_id]
    if not bancaire:
        conditions.append(c.vendeur_id == vendeur)
    type_entree, type_sortie = ("depot","retrait") if bancaire else ("entree","sortie")
    debut = request.args.get("debut", "")
    fin = request.args.get("fin", "")
    try:
        du = date.fromisoformat(debut) if debut else (date.fromisoformat(fin) if fin else date.today())
        au = date.fromisoformat(fin) if fin else None
        if debut and au and du > au:
            abort(400, "Période invalide.")
        limite = au + timedelta(days=1) if au else None
    except (ValueError, OverflowError):
        abort(400, "Date invalide.")
    filtre = db.true()
    if debut or fin:
        filtre &= c.date_transaction >= du
    if limite:
        filtre &= c.date_transaction < limite
    typ = request.args.get("type", "")
    if typ in (type_entree, type_sortie):
        filtre &= c.type_transaction == typ
    terme = request.args.get("q", "").strip()
    if terme:
        filtre &= (c.description.icontains(terme, autoescape=True) |
                   c.operateur.icontains(terme, autoescape=True) |
                   c.reference.icontains(terme, autoescape=True) |
                   db.cast(c.facture_id,db.String).contains(terme))
    site = request.args.get("boutique", type=int) if centrale else None
    if site:
        filtre &= c.boutique_id == site
    periode = c.date_transaction >= du
    if limite:
        periode &= c.date_transaction < limite
    def somme(expr, condition):
        return func.coalesce(func.sum(expr).filter(condition), 0)
    v = variation(c)
    solde_actuel, numero, ouverture, entrees, sorties, total, net = db.session.execute(
        select(func.coalesce(func.sum(v), 0), func.coalesce(func.max(c.id), 0),
               somme(v, c.date_transaction < du), somme(c.montant,periode & (v > 0)),
               somme(c.montant,periode & (v < 0)), func.count().filter(filtre),
               somme(v,filtre)).where(*conditions)).one()
    nav = listes.pagination(total)
    b = Boutique.__table__
    lignes = db.session.execute(select(table,b.c.nom.label("site")).select_from(
        table.join(b,c.boutique_id == b.c.id)).where(*conditions,filtre).order_by(
        c.date_transaction.desc(),c.id.desc()).limit(nav["taille"]).offset(nav["offset"])).mappings().all()
    comptes = {}
    if gestion and not bancaire:
        soldes = select(Caisse.vendeur_id.label("id"),func.sum(variation(Caisse)).label("solde")).where(
            Caisse.boutique_id == g.site_id).group_by(Caisse.vendeur_id).subquery()
        for ident, nom, email, balance in vendeurs().outerjoin(soldes,User.id == soldes.c.id).with_entities(
                User.id, User.firstname, User.email, soldes.c.solde).order_by(User.firstname,User.id):
            comptes[ident] = (nom or email, balance or Decimal(0))
    return dict(bancaire=bancaire, centrale=centrale, gestion=gestion, vendeur=vendeur, comptes=comptes,
                nom_compte=("Banque centrale" if centrale else "Banque · "+g.site.nom) if bancaire else
                ("Caisse principale" if not vendeur else "Caisse de "+(comptes[vendeur][0] if gestion else current_user.firstname or current_user.email)),
                solde=solde_actuel, numero=numero, ouverture=ouverture, entrees=entrees, sorties=sorties,
                nav=nav, lignes=lignes, net=net, type_entree=type_entree, type_sortie=type_sortie,
                du=du, au=au, site=site, terme=terme)
