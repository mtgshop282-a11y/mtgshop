"""Clôtures de caisse et rapports de gestion."""
from datetime import date, datetime, timedelta
from uuid import uuid4
from flask import Blueprint, abort, g, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from .models import db, Caisse, CompteBancaire, ClotureCaisse
from .routes import permission_required, montant_decimal
from .rapports import construire, exporter_excel, exporter_pdf

finance = Blueprint("finance", __name__, url_prefix="/finance")


@finance.after_request
def confidentiel(reponse):
    reponse.headers["Cache-Control"] = "private, no-store"
    return reponse


def solde(modele):
    ecritures = modele.query.order_by(modele.id).all()
    total = sum(e.montant if e.type_transaction in ("entree", "depot") else -e.montant
                for e in ecritures)
    return total, ecritures[-1].id if ecritures else 0


@finance.get("/caisse")
@login_required
@permission_required("gestion_caise")
def caisse():
    attendu, numero = solde(Caisse)
    banque = solde(CompteBancaire) if current_user.has_permission("gestion_banque") else None
    historique = ClotureCaisse.query.order_by(ClotureCaisse.id.desc()).limit(50).all()
    return render_template("cloture.html", attendu=attendu, numero=numero,
                           banque=banque, historique=historique)


@finance.post("/cloturer")
@login_required
@permission_required("gestion_caise")
def cloturer():
    try:
        attendu, numero = solde(Caisse)
        if numero != request.form.get("numero", type=int):
            raise ValueError("La caisse a changé. Recomptez avant de valider.")
        compte = montant_decimal(request.form.get("compte"))
        motif = request.form.get("motif", "").strip()
        if attendu != compte and not motif:
            raise ValueError("Expliquez l’écart avant de clôturer.")
        if len(motif) > 200:
            raise ValueError("Motif trop long.")
        db.session.add(ClotureCaisse(derniere_ecriture=numero, attendu=attendu,
                        compte=compte, motif=motif, operateur=current_user.email))
        db.session.commit()
        flash("Clôture enregistrée.", "success")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Caisse déjà clôturée depuis le dernier mouvement.", "danger")
    return redirect(url_for("finance.caisse"), 303)


@finance.post("/virer")
@login_required
@permission_required("gestion_caise")
@permission_required("gestion_banque")
def virer():
    try:
        sens = request.form.get("sens")
        montant = montant_decimal(request.form.get("montant"))
        if sens not in ("vers_banque", "vers_caisse") or montant <= 0:
            raise ValueError("Indiquez le sens et un montant positif.")
        vers_banque = sens == "vers_banque"
        cash, n = solde(Caisse)
        banque, b = solde(CompteBancaire)
        if (n, b) != (request.form.get("numero", type=int), request.form.get("banque", type=int)):
            raise ValueError("Solde modifié. Vérifiez le montant avant de poursuivre.")
        if montant > (cash if vers_banque else banque):
            raise ValueError("Solde insuffisant sur le compte de départ.")
        trajet = "Caisse vers banque" if vers_banque else "Banque vers caisse"
        details = dict(montant=montant, date_transaction=datetime.now(),
                       description=f"{trajet} · {uuid4().hex[:12]} · {current_user.email}")
        db.session.add_all([Caisse(type_transaction="sortie" if vers_banque else "entree", **details),
                            CompteBancaire(type_transaction="depot" if vers_banque else "retrait", **details)])
        db.session.commit()
        flash("Virement enregistré dans les deux comptes.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("finance.caisse"), 303)


@finance.get("/rapports")
@login_required
@permission_required("voir_benefice")
def rapports():
    aujourd = date.today()
    try:
        debut = date.fromisoformat(request.args.get("debut", aujourd.replace(day=1).isoformat()))
        fin = date.fromisoformat(request.args.get("fin", aujourd.isoformat()))
        if fin < debut or (fin-debut).days >= 366:
            raise ValueError
        stop = fin + timedelta(days=1)
        avant = debut - (stop-debut)
        if avant.year < 1970 or stop.year > 9998:
            raise ValueError
    except (ValueError, OverflowError):
        return "Sélectionnez une période valide de 1 à 366 jours.", 400
    sections, indicateurs, graphe = construire(avant, debut, stop, current_user)
    titre = f"{g.site.nom} · Du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}"
    fmt = request.args.get("format")
    if fmt:
        if fmt not in ("xlsx", "pdf"):
            abort(400)
        export = exporter_excel if fmt == "xlsx" else exporter_pdf
        return send_file(export(titre, sections), as_attachment=True,
                         download_name=f"MTG-site{g.site_id}-{debut}-{fin}.{fmt}", max_age=0)
    return render_template("rapports.html", debut=debut, fin=fin, aujourd=aujourd,
                           titre=titre, sections=sections, indicateurs=indicateurs, graphe=graphe, avant=avant)
