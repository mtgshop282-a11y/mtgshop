"""Règles communes aux ventes, aux transferts et aux inventaires."""
from collections import Counter
from flask import has_request_context
from flask_login import current_user
from sqlalchemy import event, func, case
from .models import (db, Produits, TransactionsProduit, TransactionDepot,
                     LivraisonDepot, Factures, Ventes, BonDepot, LigneBonDepot)


@event.listens_for(TransactionsProduit, "before_insert")
@event.listens_for(TransactionDepot, "before_insert")
def identifier_operateur(mapper, connection, mouvement):
    if has_request_context() and current_user.is_authenticated:
        mouvement.operateur = current_user.email


def parametrer(produit, formulaire):
    code = formulaire.get("code_barres", produit.code_barres or "").strip()
    if len(code) > 64 or (code and not code.isprintable()):
        raise ValueError("Code-barres invalide.")
    if code and Produits.query.filter(Produits.code_barres == code, Produits.id != produit.id).first():
        raise ValueError("Ce code-barres appartient déjà à un autre produit.")
    seuil = int(formulaire.get("seuil", produit.seuil if produit.seuil is not None else 5))
    if not 0 <= seuil <= 2147483647:
        raise ValueError("Seuil de stock invalide.")
    produit.code_barres = code or None
    produit.seuil = seuil


EN_COURS = ("en_attente", "en_preparation", "partielle")


def quantite_restante():
    # Ne consulter les bons que pour les commandes partiellement retirées.
    sorties = db.session.query(func.coalesce(func.sum(LigneBonDepot.quantite), 0)).join(
        BonDepot, BonDepot.id == LigneBonDepot.bon_id).filter(
        BonDepot.livraison_id == LivraisonDepot.id, LigneBonDepot.vente_id == Ventes.id
    ).correlate(Ventes, LivraisonDepot).scalar_subquery()
    return case((LivraisonDepot.statut == "partielle", Ventes.quantite - sorties),
                else_=Ventes.quantite)


def ligne_depot():
    return (Factures.type_livraison == "depot") | (
        (Factures.type_livraison == "mixte") & Ventes.retrait_depot.is_(True))


def reserve_produit():
    """Sous-requête corrélée aux produits visibles dans une recherche ou un panier."""
    return db.session.query(func.coalesce(func.sum(quantite_restante()), 0)).select_from(Ventes).join(
        LivraisonDepot, LivraisonDepot.facture_id == Ventes.facture_id).join(
        Factures, Factures.id == Ventes.facture_id).filter(
        Ventes.produit_id == Produits.id, LivraisonDepot.statut.in_(EN_COURS),
        Factures.annulee.is_not(True), ligne_depot()
    ).correlate(Produits).scalar_subquery()


def reservations(exclure=None, produits=None):
    requete = db.session.query(Ventes.produit_id, func.sum(quantite_restante())).join(
        LivraisonDepot, LivraisonDepot.facture_id == Ventes.facture_id
    ).join(Factures, Factures.id == Ventes.facture_id).filter(
        LivraisonDepot.statut.in_(EN_COURS),
        Factures.annulee.is_not(True), ligne_depot())
    if produits is not None:
        requete = requete.filter(Ventes.produit_id.in_(produits))
    if exclure is not None:
        requete = requete.filter(Ventes.facture_id != exclure)
    return dict(requete.group_by(Ventes.produit_id).all())


def verifier_depot(lignes, exclure=None):
    demande = Counter()
    for identifiant, quantite in lignes:
        demande[int(identifiant)] += quantite
    produits = Produits.query.filter(Produits.id.in_(demande)).order_by(
        Produits.id).with_for_update().populate_existing().all()
    if len(produits) != len(demande):
        raise ValueError("Produit introuvable.")
    reserves = reservations(exclure, produits=demande.keys())
    for p in produits:
        libre = (p.quantite_depot or 0) - reserves.get(p.id, 0)
        if demande[p.id] > libre:
            raise ValueError(f"{p.nom} : stock libre au dépôt insuffisant ({max(0, libre)}).")


def mouvement(formulaire):
    p = Produits.query.filter_by(id=int(formulaire["produit_id"])).with_for_update().first_or_404()
    mag, dep = p.quantite, p.quantite_depot or 0
    if (mag, dep) != (int(formulaire["magasin"]), int(formulaire["depot"])):
        raise ValueError("Le stock a changé. Vérifiez les quantités avant de recommencer.")
    operation = formulaire["operation"]
    n = int(formulaire["quantite"])
    motif = formulaire.get("motif", "").strip()
    if operation not in ("vers_magasin", "vers_depot", "compter_magasin", "compter_depot"):
        raise ValueError("Opération inconnue.")
    if n < 0 or n > 2147483647 or (operation.startswith("vers") and not n):
        raise ValueError("Quantité invalide.")
    if operation.startswith("compter") and not motif:
        raise ValueError("Indiquez le motif de la correction.")
    dm, dd = {"vers_magasin": (n, -n), "vers_depot": (-n, n),
              "compter_magasin": (n-mag, 0), "compter_depot": (0, n-dep)}[operation]
    if not dm and not dd:
        raise ValueError("Stock déjà conforme au comptage.")
    if mag + dm < 0 or max(mag + dm, dep + dd) > 2147483647:
        raise ValueError("Quantité incompatible avec le stock.")
    if dd < 0:
        verifier_depot([(p.id, -dd)])
    p.quantite, p.quantite_depot = mag + dm, dep + dd
    libelle = "Transfert" if dm and dd else "Inventaire"
    if dm:
        db.session.add(TransactionsProduit(produit_id=p.id, quantite=abs(dm),
            type="entree" if dm > 0 else "sortie",
            description=f"{libelle} · {mag} → {p.quantite} · {motif}"))
    if dd:
        db.session.add(TransactionDepot(produit_id=p.id, quantite=abs(dd),
            type_transaction="entree" if dd > 0 else "sortie",
            description=f"{libelle} · {dep} → {p.quantite_depot} · {motif}"))
    db.session.commit()
    return f"{p.nom} · Magasin {mag + dm} · Dépôt {dep + dd}"
