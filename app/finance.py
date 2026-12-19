"""Clôtures de caisse et rapports de gestion."""
from datetime import date, datetime, timedelta
from . import tresorerie as treso
from .tresorerie import solde
from flask import Blueprint, abort, g, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from .models import db, Caisse, CompteBancaire, ClotureCaisse, User
from .routes import permission_required, montant_decimal
from .rapports import construire, exporter_excel, exporter_pdf

finance = Blueprint("finance", __name__, url_prefix="/finance")


@finance.after_request
def confidentiel(reponse):
    reponse.headers["Cache-Control"] = "private, no-store"
    return reponse


@finance.get("/caisse")
@login_required
def caisse():
    vendeur = treso.titulaire(request.args)
    gestion = current_user.has_permission("gestion_caise")
    attendu, numero = solde(Caisse, vendeur)
    banque = principale = None
    if vendeur:
        if gestion:
            principale = solde(Caisse)
        compte = db.session.get(User, vendeur)
        nom = compte.firstname or compte.email
    else:
        nom = "Caisse principale"
        if current_user.has_permission("gestion_banque"):
            banque = solde(CompteBancaire, centrale=current_user.is_admin())
    historique = ClotureCaisse.query.filter_by(vendeur_id=vendeur).order_by(
        ClotureCaisse.id.desc()).limit(25).all()
    return render_template("cloture.html", attendu=attendu, numero=numero, nom=nom,
                           vendeur=vendeur, principale=principale, banque=banque, historique=historique)


@finance.post("/cloturer")
@login_required
def cloturer():
    vendeur = treso.titulaire(request.form)
    try:
        treso.verrouiller()
        attendu, numero = solde(Caisse, vendeur)
        if numero != request.form.get("numero", type=int):
            raise ValueError("La caisse a changé. Recomptez avant de valider.")
        if vendeur and not numero:
            raise ValueError("Aucune écriture à clôturer.")
        compte = montant_decimal(request.form.get("compte"))
        motif = request.form.get("motif", "").strip()
        if attendu != compte and not motif:
            raise ValueError("Expliquez l’écart avant de clôturer.")
        if len(motif) > 200:
            raise ValueError("Motif trop long.")
        db.session.add(ClotureCaisse(vendeur_id=vendeur, derniere_ecriture=numero, attendu=attendu,
                        compte=compte, motif=motif, operateur=current_user.email))
        db.session.commit()
        flash("Clôture enregistrée. Le comptage ne déplace pas les fonds.", "success")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Caisse déjà clôturée depuis le dernier mouvement.", "danger")
    return redirect(url_for("finance.caisse",vendeur=vendeur or 0), 303)


@finance.post("/virer")
@login_required
def virer():
    vendeur = treso.titulaire(request.form)
    try:
        ref = treso.transfert(request.form.get("sens"), montant_decimal(request.form.get("montant")),
            vendeur, request.form.get("numero",type=int), request.form.get("banque",type=int),
            request.form.get("principale",type=int))
        db.session.commit()
        flash("Transfert enregistré dans les deux comptes · " + ref[:12], "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("finance.caisse", vendeur=vendeur or 0), 303)


@finance.get("/justificatif/<compte>/<int:id>")
@login_required
def justificatif(compte, id):
    if compte == "banque":
        if not current_user.has_permission("gestion_banque"):
            abort(403)
        modele = CompteBancaire
    elif compte == "caisse":
        treso.acces_caisse()
        modele = Caisse
    else:
        abort(404)
    e = modele.query.filter_by(id=id).first_or_404()
    if compte == "caisse" and not current_user.has_permission("gestion_caise") and e.vendeur_id != current_user.id:
        abort(403)
    nom = "Banque centrale" if compte == "banque" else "Caisse principale"
    if compte == "caisse" and e.vendeur_id:
        user = db.session.get(User, e.vendeur_id)
        nom = "Caisse de " + (user.firstname or user.email)
    return render_template("justificatif.html", e=e, nom=nom, compte=compte, facture=None)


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
