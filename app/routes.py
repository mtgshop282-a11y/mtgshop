from flask import g, Blueprint, render_template, request, redirect, url_for, flash, make_response, current_app, jsonify, send_file, send_from_directory, session
import os, shutil, zipfile, io, sqlite3, tempfile, logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlparse
import uuid, hashlib, json
from types import SimpleNamespace
from sqlalchemy import case
from .models import RecuVente, BonDepot, LigneBonDepot
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename
from flask_login import login_user, logout_user, login_required, current_user
from . import login_manager
from PIL import Image
from functools import wraps
from sqlalchemy import func, or_
from .models import db, Produits, Factures, Ventes, Benefices, Panier, TransactionsProduit, Depenses, TransactionDepot, Caisse, CompteBancaire, User, bcrypt, ProduitsEnRoute, Paiements, LivraisonDepot, Clients

from . import stocks, listes
from sqlalchemy.orm import joinedload, contains_eager

# Création du Blueprint
bp = Blueprint('routes', __name__)
logger = logging.getLogger(__name__)

def montant_decimal(valeur):
    try:
        valeur = Decimal(str(valeur))
        if not valeur.is_finite() or valeur < 0 or valeur >= 10**14:
            raise ValueError
        resultat = valeur.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if resultat >= 10**14:
            raise ValueError
        return resultat
    except (InvalidOperation, ValueError):
        raise ValueError("Montant invalide") from None


EPSILON_MONTANT = Decimal("0.005")
TYPES_LIVRAISON = ('sur_place', 'depot')


def _url_locale_sure(cible):
    """Vrai si l'URL de redirection reste sur ce site (évite les redirections ouvertes)."""
    if not cible:
        return False
    parsed = urlparse(cible)
    return not parsed.netloc and not parsed.scheme and cible.startswith('/') and not cible.startswith('//')


def _sauver_photo(photo):
    """Enregistre une photo envoyée (jpg/jpeg/png uniquement) et retourne son chemin relatif à /static."""
    if not allowed_file(photo.filename):
        raise ValueError("Format de photo non autorisé (jpg, jpeg ou png uniquement).")
    from PIL import Image, ImageOps
    with Image.open(photo.stream, formats=("JPEG", "PNG")) as image:
        if image.width * image.height > 16000000:
            raise ValueError("Image trop grande")
        image.thumbnail((800, 800))
        image = ImageOps.exif_transpose(image).convert("RGB")
        unique_filename = uuid.uuid4().hex + ".jpg"
        image.save(os.path.join(current_app.config['UPLOAD_FOLDER'], unique_filename), quality=86)
    return f"uploads/{unique_filename}"


def _supprimer_photo(chemin_relatif):
    """Supprime l'ancienne photo d'un utilisateur, sans toucher aux images par défaut."""
    if not chemin_relatif:
        return
    nom = os.path.basename(chemin_relatif)
    if nom in ('default.png', 'logo.png'):
        return
    delete_file(os.path.join(current_app.config['UPLOAD_FOLDER'], nom))


MODES_CAISSE = ('cash', 'comptant', 'especes')
MODES_BANQUE = ('virement',)


def _ecrire_tresorerie(mode, sens, montant, description, facture_id):
    """Écriture automatique liée à une facture.
    sens : 'entree' (argent reçu) ou 'sortie' (argent rendu).
    Espèces -> caisse ; virement -> compte bancaire ; autres modes (Mobile Money,
    chèque…) : rien, le paiement reste tracé dans l'historique des paiements."""
    montant = montant_decimal(montant or 0)
    if montant <= EPSILON_MONTANT:
        return
    mode = (mode or 'cash').lower()
    if mode in MODES_CAISSE:
        db.session.add(Caisse(type_transaction='entree' if sens == 'entree' else 'sortie',
                              montant=montant, description=description,
                              date_transaction=datetime.now(), facture_id=facture_id))
    elif mode in MODES_BANQUE:
        db.session.add(CompteBancaire(type_transaction='depot' if sens == 'entree' else 'retrait',
                                      montant=montant, description=description,
                                      date_transaction=datetime.now(), facture_id=facture_id))


def _soldes_tresorerie_facture(facture_id):
    """Montants nets (reçus - rendus) enregistrés automatiquement pour une facture."""
    caisse = sum(c.montant if c.type_transaction == 'entree' else -c.montant
                 for c in Caisse.query.filter_by(facture_id=facture_id).all())
    banque = sum(b.montant if b.type_transaction == 'depot' else -b.montant
                 for b in CompteBancaire.query.filter_by(facture_id=facture_id).all())
    return round(caisse, 2), round(banque, 2)


def peut_voir_couts(user):
    """Coûts d'achat agrégés (valeur du stock) : réservés à l'administrateur et aux
    comptes autorisés à voir les bénéfices."""
    return bool(user and user.is_authenticated and user.has_permission('voir_benefice'))


def _livraison_effectuee(facture_id):
    """Livraison intégrale, y compris les anciennes commandes sans bon."""
    livraison = LivraisonDepot.query.filter_by(facture_id=facture_id).first()
    return livraison is not None and livraison.statut == 'livree'

# Décorateur pour vérifier les permissions
def permission_required(permission):
    """
    Décorateur pour vérifier si l'utilisateur a la permission nécessaire.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not current_user.has_permission(permission):
                flash("Accès refusé. Vous n'avez pas les permissions nécessaires.", 'danger')
                return redirect(url_for('routes.index'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# Context processor
@bp.app_context_processor
def inject_common_variables():
    common_vars = {'factures_credit_count': 0, 'peut_voir_couts': peut_voir_couts(current_user)}
    
    try:
        if current_user.is_authenticated and hasattr(g, 'site_id'):
            if not hasattr(g, 'alertes'):
                g.alertes = _compteurs_alertes()
            common_vars['factures_credit_count'] = g.alertes.get('credit', 0)
    except Exception as e:
        logger.warning(f"Erreur dans le context processor: {e}")
        common_vars['factures_credit_count'] = 0
        
    return common_vars

# ==================== ROUTES D'AUTHENTIFICATION ====================

@bp.route('/')
@login_required
def index():
    """Tableau de bord : indicateurs adaptés aux permissions de l'utilisateur."""
    non_annulee = or_(Factures.annulee == False, Factures.annulee.is_(None))
    from .rapports import minuit_utc
    debut_jour = minuit_utc(datetime.now().date())
    debut_mois = minuit_utc(datetime.now().date().replace(day=1))


    dashboard = {}
    g.alertes = {}
    voir_stock = current_user.has_permission('voir_stock_boutique') or current_user.has_permission('gestion_produits')
    indicateurs = [func.count(Produits.id).label('total_produits')]
    if voir_stock:
        indicateurs.extend([
            func.count(Produits.id).filter(Produits.quantite > 0).label('disponibles'),
            func.count(Produits.id).filter(Produits.quantite <= Produits.seuil).label('stock_bas_count'),
            func.count(Produits.id).filter(Produits.quantite <= 0).label('ruptures')
        ])
    dashboard.update(db.session.query(*indicateurs).one()._mapping)

    if current_user.has_permission('voir_historique_vente') or current_user.has_permission('gestion_ventes'):
        jour = Factures.date_facture >= debut_jour
        mois = Factures.date_facture >= debut_mois
        credit = Factures.montant_credit > 0
        totaux = db.session.query(
            func.count(Factures.id).filter(jour), func.sum(Factures.montant_total).filter(jour),
            func.count(Factures.id).filter(mois), func.sum(Factures.montant_total).filter(mois),
            func.count(Factures.id).filter(credit), func.sum(Factures.montant_credit).filter(credit)
        ).filter(non_annulee, or_(mois, credit)).one()
        dashboard['ventes_jour'], dashboard['ca_jour'] = totaux[0], float(totaux[1] or 0)
        dashboard['ventes_mois'], dashboard['ca_mois'] = totaux[2], float(totaux[3] or 0)
        dashboard['credit_factures'] = totaux[4]
        if current_user.has_permission('voir_historique_vente'):
            g.alertes['credit'] = totaux[4]
        dashboard['credit_total'] = float(totaux[5] or 0)
        dashboard['dernieres_factures'] = Factures.query.filter(non_annulee) \
            .order_by(Factures.date_facture.desc()).limit(6).all()

    if voir_stock:
        g.alertes.update(bas=dashboard['stock_bas_count'], ruptures=dashboard['ruptures'])
        dashboard['stock_bas'] = Produits.query.filter(Produits.quantite <= Produits.seuil) \
            .order_by(Produits.quantite.asc(), Produits.nom.asc()).limit(6).all()



    if current_user.has_permission('gestion_depot'):
        g.alertes['livraisons'] = dashboard['livraisons_attente'] = LivraisonDepot.query \
            .filter(LivraisonDepot.statut.in_(stocks.EN_COURS)).count()

    transactions = TransactionsProduit.query.order_by(TransactionsProduit.date_transaction.desc()).limit(5).all()
    return render_template('index.html', d=dashboard, transactions=transactions,
                           total_produits=dashboard['total_produits'])

# ==================== SANTÉ (réveil du serveur) ====================

@bp.get('/api/alertes')
@login_required
def alertes():
    return jsonify(_compteurs_alertes()), 200, {'Cache-Control': 'no-store'}


def _compteurs_alertes():
    # Un seul aller-retour. Chaque sous-requête est limitée à la boutique active.
    colonnes = []
    def compteur(modele, condition, nom):
        return db.session.query(func.count(modele.id)).filter(
            modele.boutique_id == g.site_id, condition).scalar_subquery().label(nom)

    if current_user.has_permission('voir_historique_vente'):
        colonnes.append(compteur(Factures, (Factures.montant_credit > 0) &
                                  Factures.annulee.is_not(True), 'credit'))
    if current_user.has_permission('gestion_depot'):
        colonnes.append(compteur(LivraisonDepot, LivraisonDepot.statut.in_(
            stocks.EN_COURS), 'livraisons'))
    if current_user.has_permission('voir_stock_boutique') or current_user.has_permission('gestion_produits'):
        colonnes.extend([
            func.count(Produits.id).filter(Produits.quantite <= Produits.seuil).label('bas'),
            func.count(Produits.id).filter(Produits.quantite <= 0).label('ruptures')])
        requete = db.session.query(*colonnes).filter(Produits.boutique_id == g.site_id)
    elif colonnes:
        requete = db.session.query(*colonnes)
    else:
        return {}
    return dict(requete.one()._mapping)


# Réutiliser les réponses commerciales et les pages déjà demandées. Le panier,
# la recherche, les fichiers statiques et la sonde de santé ne lancent aucun suivi.
_OPERATIONS_ALERTES = {
    'routes.api_finaliser_vente', 'routes.confirmation_vente', 'routes.annuler_facture',
    'routes.modifier_facture', 'routes.update_statut_livraison', 'routes.paiement_client',
    'routes.marquer_facture_payee', 'routes.ajouter_transaction', 'routes.inventaire',
    'routes.ajouter_produit', 'routes.modifier_produit', 'routes.supprimer_produit',
    'routes.receptionner_produit_en_route', 'routes.ajouter_transaction_depot'
}


@bp.after_app_request
def transmettre_alertes(reponse):
    if (reponse.status_code != 200 or not getattr(g, 'contexte', None)
            or request.headers.get('X-Contexte') != g.contexte):
        return reponse
    try:
        if reponse.is_json and request.endpoint in _OPERATIONS_ALERTES:
            if reponse.get_json().get('success'):
                g.alertes = _compteurs_alertes()
        if hasattr(g, 'alertes'):
            reponse.headers['X-MKM-Alertes'] = json.dumps(g.alertes, separators=(',', ':'))
    except Exception:
        # Une vente déjà validée reste confirmée si la lecture des alertes échoue.
        logger.warning("Actualisation des alertes indisponible", exc_info=True)
    return reponse


@bp.route('/sante')
def sante():
    """Contrôle HTTP sans requête SQL."""
    return 'ok', 200, {'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store'}


# ==================== APPLICATION INSTALLABLE (PWA) ====================

@bp.route('/sw.js')
def service_worker():
    """Service worker servi depuis la racine pour couvrir toute l'application."""
    reponse = send_from_directory(current_app.static_folder, 'sw.js',
                                  mimetype='application/javascript', max_age=0)
    reponse.headers['Cache-Control'] = 'no-cache'
    return reponse


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('routes.index'))
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        password = request.form.get('password') or ''
        user = User.query.filter(func.lower(User.email) == email.lower()).first() if email else None

        if user and password and bcrypt.check_password_hash(user.password, password):
            from .reseau import connecter
            login_user(user)
            connecter(user)
            flash('Connexion réussie!', 'success')
            cible = request.args.get('next')
            reponse = redirect(cible if _url_locale_sure(cible) else url_for('routes.index'))
            reponse.set_cookie('session_id', str(uuid.uuid4()), httponly=True,
                               secure=current_app.config['SESSION_COOKIE_SECURE'], samesite='Lax')
            return reponse
        else:
            flash('Email ou mot de passe incorrect.', 'danger')
    return render_template('login.html')

@bp.route('/logout')
@login_required
def logout():
    from .reseau import fermer
    fermer()
    logout_user()
    flash("Vous avez été déconnecté avec succès.", 'success')
    return redirect(url_for('routes.login'))

@bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        try:
            email = request.form.get('email', '').strip()
            if not email:
                raise ValueError("L'email est obligatoire.")
            existant = User.query.filter(func.lower(User.email) == email.lower(), User.id != current_user.id).first()
            if existant:
                raise ValueError("Cet email est déjà utilisé par un autre utilisateur.")

            current_user.firstname = request.form.get('firstname', '').strip()
            current_user.lastname = request.form.get('lastname', '').strip()
            current_user.email = email

            if request.form.get('password'):
                current_user.set_password(request.form['password'])

            photo = request.files.get('photo')
            if photo and photo.filename != '':
                nouvelle_photo = _sauver_photo(photo)
                _supprimer_photo(current_user.photo)
                current_user.photo = nouvelle_photo

            db.session.commit()
            flash("Profil mis à jour avec succès !", 'success')
        except ValueError as e:
            db.session.rollback()
            flash(str(e), 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f"Erreur lors de la mise à jour du profil : {str(e)}", 'danger')
    return render_template('profile.html', user=current_user)

@bp.route('/parametres')
@login_required
def parametres():
    return render_template('parametres.html')

# ==================== ROUTES DE GESTION DES PRODUITS ====================

@bp.route('/gestion_produits')
@login_required
@permission_required('gestion_produits')
def gestion_produits():
    produits = Produits.query.all()
    return render_template('gestion_produits.html', produits=produits)

@bp.route('/ajouter_produit', methods=['POST'])
@login_required
@permission_required('gestion_produits')
def ajouter_produit():
    try:
        nom = request.form['nom'].strip()
        description = request.form.get('description', '')
        prix = montant_decimal(request.form['prix'])
        prix_achat = montant_decimal(request.form['prix_achat'])

        if not nom or prix < 0 or prix_achat < 0:
            flash("Nom obligatoire et prix positifs requis.", "danger")
            return redirect(url_for('routes.gestion_produits'))

        if Produits.query.filter(func.lower(Produits.nom) == nom.lower()).first():
            flash("Le produit existe déjà!", "danger")
            return redirect(url_for('routes.gestion_produits'))

        nouveau_produit = Produits(
            nom=nom,
            description=description,
            prix=prix,
            prix_achat=prix_achat,
            quantite=0
        )
        stocks.parametrer(nouveau_produit, request.form)
        db.session.add(nouveau_produit)
        db.session.commit()
        flash("Produit ajouté avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout du produit: {e}", "danger")
    return redirect(url_for('routes.gestion_produits'))

@bp.route('/modifier_produit/<int:id>', methods=['POST'])
@login_required
@permission_required('gestion_produits')
def modifier_produit(id):
    produit = Produits.query.get_or_404(id)
    try:
        stocks.parametrer(produit, request.form)
        produit.nom = request.form['nom']
        produit.description = request.form['description']
        produit.prix = montant_decimal(request.form['prix'])
        produit.prix_achat = montant_decimal(request.form['prix_achat'])
        db.session.commit()
        flash("Produit modifié avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la modification du produit: {e}", "danger")
    return redirect(url_for('routes.gestion_produits'))

@bp.route('/supprimer_produit', methods=['POST'])
@login_required
@permission_required('gestion_produits')
def supprimer_produit():
    id = request.form['idDel']
    produit = Produits.query.get_or_404(id)
    if (produit.quantite or produit.quantite_depot or produit.en_route
            or produit.transactions or produit.transactions_depot):
        flash("Suppression impossible : stock ou mouvements existants.", "danger")
        return redirect(url_for('routes.gestion_produits'))
    # Un produit déjà vendu ne peut pas être supprimé : les factures deviendraient illisibles
    if Ventes.query.filter_by(produit_id=produit.id).first():
        flash("Impossible de supprimer ce produit : il apparaît dans des factures existantes.", "danger")
        return redirect(url_for('routes.gestion_produits'))
    try:
        Panier.query.filter_by(produit_id=produit.id).delete()
        db.session.delete(produit)
        db.session.commit()
        flash("Produit supprimé avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la suppression du produit: {e}", "danger")
    return redirect(url_for('routes.gestion_produits'))

@bp.route('/search_produits')
@login_required
def search_produits():
    query = request.args.get('q', '').strip()
    if query:
        produits = Produits.query.filter(Produits.nom.ilike(f'%{query}%')).all()
        produits_data = [{
            'id': produit.id,
            'nom': produit.nom,
            'quantite': produit.quantite,
            'prix': produit.prix
        } for produit in produits]
        return jsonify(produits_data)
    return jsonify([])

# ==================== ROUTES DE TRANSACTIONS STOCK ====================

@bp.route('/entrees_sorties')
@login_required
@permission_required('gestion_produits')
def entrees_sorties():
    return listes.mouvements()


@bp.route('/ajouter_transaction', methods=['POST'])
@login_required
@permission_required('gestion_produits')
def ajouter_transaction():
    try:
        produit_id = int(request.form['produit_id'])
        type_transaction = request.form['type']
        quantite = int(request.form['quantite'])
        description = request.form.get('description', '')

        produit = Produits.query.get_or_404(produit_id)

        if quantite <= 0:
            flash("La quantité doit être supérieure à 0.", "danger")
            return redirect(url_for('routes.entrees_sorties'))

        if type_transaction not in ('entree', 'sortie'):
            flash("Type de transaction invalide.", "danger")
            return redirect(url_for('routes.entrees_sorties'))
        colonne = Produits.quantite
        variation = quantite if type_transaction == 'entree' else -quantite
        stock = func.coalesce(colonne, 0)
        if not Produits.query.filter(Produits.id == produit_id, stock + variation >= 0).update(
                {colonne: stock + variation}, synchronize_session=False):
            db.session.rollback()
            flash("Quantité insuffisante en stock.", "danger")
            return redirect(url_for('routes.entrees_sorties'))

        nouvelle_transaction = TransactionsProduit(
            produit_id=produit_id,
            type=type_transaction,
            quantite=quantite,
            description=description
        )
        db.session.add(nouvelle_transaction)
        db.session.commit()
        flash("Transaction ajoutée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout de la transaction: {e}", "danger")
    return redirect(url_for('routes.entrees_sorties'))

# ==================== ROUTES DE VENTES ====================
# ==================== NOUVELLES ROUTES API POUR VENTES AJAX ====================

def _panier_json(session_id):
    """Contenu du panier d'une session : (lignes, total)."""
    lignes, total = [], 0
    if not session_id:
        return lignes, total
    articles = db.session.query(Panier, Produits, stocks.reserve_produit()).select_from(
        Panier).outerjoin(Produits, Produits.id == Panier.produit_id).filter(
        Panier.session_id == session_id).order_by(Panier.id)
    for item, prod, reserve in articles:
        item_total = round(item.quantite * item.prix, 2)
        lignes.append({
            'id': item.id,
            'produit_id': item.produit_id,
            'produit_nom': prod.nom if prod else 'Produit supprimé',
            'quantite': item.quantite,
            'prix': item.prix,
            'prix_catalogue': prod.prix if prod else item.prix,
            'stock_magasin': (prod.quantite or 0) if prod else 0,
            'stock_depot': max(0, (prod.quantite_depot or 0) - reserve) if prod else 0,
            'total': item_total
        })
        total += item_total
    return lignes, round(total, 2)


@bp.route('/api/panier/ajouter', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def api_ajouter_au_panier():
    """API AJAX pour ajouter un produit au panier"""
    try:
        data = request.get_json()
        code = str(data.get('code_barres') or '').strip()
        if code:
            article = Produits.query.filter_by(code_barres=code).first()
            if not article:
                return jsonify(success=False, message="Code-barres inconnu."), 404
            produit_id, quantite, prix = article.id, 1, article.prix
        else:
            produit_id = int(data['produit_id'])
            quantite = int(data['quantite'])
            prix = montant_decimal(data['prix'])
        
        if quantite <= 0 or prix <= 0:
            return jsonify({
                'success': False,
                'message': 'La quantité et le prix doivent être positifs.'
            }), 400
        
        produit_ajoute = Produits.query.get(produit_id)
        if not produit_ajoute:
            return jsonify({
                'success': False,
                'message': 'Produit introuvable.'
            }), 404

        # La vente sous le prix d'achat est permise (soldes, déstockage) : le prix d'achat
        # reste figé sur la ligne de vente, la perte apparaît donc dans les bénéfices.

        session_id = request.cookies.get('session_id')
        if not session_id:
            session_id = str(uuid.uuid4())

        # Produit déjà dans le panier : on ajoute la quantité (au nouveau prix saisi)
        item_existant = Panier.query.filter_by(
            produit_id=produit_id,
            session_id=session_id
        ).first()

        if item_existant:
            item_existant.quantite += quantite
            if not code:
                item_existant.prix = prix
            message = f'Quantité de {produit_ajoute.nom} portée à {item_existant.quantite}'
        else:
            db.session.add(Panier(
                produit_id=produit_id,
                quantite=quantite,
                prix=prix,
                session_id=session_id
            ))
            message = f'{produit_ajoute.nom} ajouté au panier'
        panier_data, total = _panier_json(session_id)
        db.session.commit()
        return jsonify({
            'success': True,
            'message': message,
            'panier': panier_data,
            'total': total,
            'session_id': session_id
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'Erreur: {str(e)}'
        }), 500


@bp.route('/api/panier/modifier/<int:id>', methods=['PUT'])
@login_required
@permission_required('gestion_ventes')
def api_modifier_panier(id):
    """Modifie la quantité et/ou le prix unitaire d'un article du panier."""
    try:
        item = Panier.query.get_or_404(id)
        if item.session_id != request.cookies.get('session_id'):
            return jsonify({'success': False, 'message': "Cet article n'appartient pas à votre panier."}), 403

        data = request.get_json() or {}
        quantite = int(data.get('quantite', item.quantite))
        prix = montant_decimal(data.get('prix', item.prix))
        if quantite <= 0 or prix <= 0:
            return jsonify({'success': False, 'message': 'La quantité et le prix doivent être positifs.'}), 400

        item.quantite = quantite
        item.prix = prix
        db.session.commit()

        panier_data, total = _panier_json(item.session_id)
        avertissement = None
        if item.produit and quantite > (item.produit.quantite or 0):
            avertissement = (f"Stock magasin de {item.produit.nom} : {item.produit.quantite or 0}. "
                             f"Une vente sur place sera refusée, sauf livraison au dépôt.")
        return jsonify({'success': True, 'message': 'Panier mis à jour', 'avertissement': avertissement,
                        'panier': panier_data, 'total': total})
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Quantité ou prix invalide.'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Erreur: {str(e)}'}), 500


@bp.route('/api/panier/supprimer/<int:id>', methods=['DELETE'])
@login_required
@permission_required('gestion_ventes')
def api_supprimer_du_panier(id):
    """API AJAX pour supprimer un produit du panier"""
    try:
        item_panier = Panier.query.get_or_404(id)
        # Un vendeur ne peut retirer que les articles de son propre panier
        if item_panier.session_id != request.cookies.get('session_id'):
            return jsonify({
                'success': False,
                'message': "Cet article n'appartient pas à votre panier."
            }), 403
        db.session.delete(item_panier)
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': 'Produit supprimé du panier',
            'item_id': id
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'Erreur: {str(e)}'
        }), 500


@bp.route('/api/panier/vider', methods=['DELETE'])
@login_required
@permission_required('gestion_ventes')
def api_vider_panier():
    """API AJAX pour vider le panier"""
    try:
        session_id = request.cookies.get('session_id')
        if session_id:
            Panier.query.filter_by(session_id=session_id).delete()
            db.session.commit()
        
        return jsonify({
            'success': True,
            'message': 'Panier vidé avec succès'
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'Erreur: {str(e)}'
        }), 500


@bp.route('/api/panier/contenu')
@login_required
@permission_required('gestion_ventes')
def api_get_panier():
    """API AJAX pour récupérer le contenu du panier"""
    try:
        panier_data, total = _panier_json(request.cookies.get('session_id'))
        return jsonify({
            'success': True,
            'panier': panier_data,
            'total': total,
            'count': len(panier_data)
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Erreur: {str(e)}'
        }), 500


@bp.route('/api/produits/search')
@login_required
def api_search_produits():
    """API AJAX pour rechercher des produits"""
    try:
        query = request.args.get('q', '').strip()
        
        code = request.args.get('code', '').strip()
        recherche = db.session.query(Produits, stocks.reserve_produit())
        if code:
            produits = recherche.filter_by(code_barres=code).all()
        elif not query:
            # Retourner tous les produits ou les plus populaires
            produits = recherche.order_by(Produits.nom.asc()).limit(50).all()
        else:
            produits = recherche.filter(
                or_(Produits.nom.ilike(f'%{query}%'), Produits.code_barres == query)
            ).order_by(Produits.nom.asc()).all()
        
        produits_data = []
        for produit, reserve in produits:
            produits_data.append({
                'id': produit.id,
                'nom': produit.nom,
                'description': produit.description,
                'code_barres': produit.code_barres,
                'prix': float(produit.prix),
                'quantite': produit.quantite,
                'quantite_depot': produit.quantite_depot,
                'libre_depot': max(0, (produit.quantite_depot or 0) - reserve)
            })
        
        return jsonify({
            'success': True,
            'produits': produits_data,
            'count': len(produits_data)
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Erreur: {str(e)}'
        }), 500


def _recu(cle):
    return db.session.get(RecuVente, (g.site_id, current_user.id, cle))


@bp.get('/api/ventes/confirmation/<uuid:cle>')
@login_required
@permission_required('gestion_ventes')
def confirmation_vente(cle):
    recu = _recu(str(cle))
    if recu:
        return current_app.response_class(recu.ticket, mimetype="application/json")
    return jsonify(success=False, message="Aucune confirmation disponible."), 404


def _articles_caisse(articles):
    """Le navigateur prépare le panier. Prix négociés et stocks sont validés ici."""
    if not isinstance(articles, list) or not 1 <= len(articles) <= 500:
        raise ValueError("Le panier doit contenir entre 1 et 500 lignes.")
    panier = []
    for n, ligne in enumerate(articles, 1):
        if not isinstance(ligne, dict):
            raise ValueError("Article invalide.")
        pid, q, mode = (ligne.get(k) for k in ("produit_id", "quantite", "retrait"))
        prix = montant_decimal(ligne.get("prix"))
        if (type(pid) is not int or not 0 < pid <= 2147483647 or type(q) is not int
                or not 0 < q <= 2147483647 or prix <= 0 or mode not in TYPES_LIVRAISON):
            raise ValueError("Vérifiez les quantités, les prix et le lieu de retrait.")
        panier.append(SimpleNamespace(id=n, produit_id=pid, quantite=q, prix=prix, retrait=mode))
    produits = {p.id:p for p in Produits.query.filter(
        Produits.id.in_({i.produit_id for i in panier})).order_by(Produits.id).with_for_update().all()}
    for item in panier:
        if item.produit_id not in produits:
            raise ValueError("Article indisponible dans cette boutique.")
        item.produit = produits[item.produit_id]
    return panier


@bp.route('/api/ventes/finaliser', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def api_finaliser_vente():
    """API AJAX pour finaliser une vente"""
    cle = request.headers.get("Idempotency-Key")
    try:
        data = request.get_json()
        if cle is not None:
            try:
                cle = str(uuid.UUID(cle))
            except ValueError:
                return jsonify(success=False, message="Identifiant de vente invalide."), 400
            empreinte = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

        nom_client = data.get('nom_client', '').strip()
        client_id = data.get('client_id')
        paiement_type = data.get('paiement_type', 'comptant')
        try:
            cash = Decimal(str(data.get('montant_cash', 0)))
            if not cash.is_finite() or cash < 0:
                raise ValueError
            montant_cash = montant_decimal(cash)
        except (ValueError, InvalidOperation):
            return jsonify(success=False, message="Montant invalide."), 400
        type_livraison = data.get('type_livraison', 'sur_place')
        lieu_retrait = data.get('lieu_retrait', 'magasin')

        if type_livraison not in TYPES_LIVRAISON:
            return jsonify({'success': False, 'message': 'Type de livraison invalide.'}), 400

        # Détecter si c'est une vente à crédit
        if paiement_type not in ('comptant', 'credit'):
            return jsonify(success=False, message="Type de paiement invalide."), 400
        paiement_credit_requested = (paiement_type == 'credit')

        if client_id:
            try:
                client_id = int(client_id)
                client = Clients.query.get(client_id)
                if client:
                    nom_client = client.nom.strip()
                else:
                    return jsonify({'success': False, 'message': 'Client fidèle introuvable.'}), 400
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Identifiant client invalide.'}), 400

        # Pour les ventes à crédit, la sélection d'un client fidèle est obligatoire
        if paiement_credit_requested and not client_id:
            return jsonify({'success': False, 'message': "Pour une vente à crédit, la sélection d'un client fidèle est obligatoire."}), 400
        
        session_id = request.cookies.get('session_id')
        if not session_id:
            return jsonify({
                'success': False,
                'message': 'Session invalide.'
            }), 400
        
        direct = "articles_caisse" in data
        if direct:
            if not cle or not isinstance(data.get("lignes"), list):
                return jsonify(success=False, message="Référence de caisse manquante."), 400
            try:
                panier = _articles_caisse(data["articles_caisse"])
            except ValueError as erreur:
                return jsonify(success=False, message=str(erreur)), 400
            modes = {i.retrait for i in panier}
            type_livraison = "mixte" if len(modes) > 1 else panier[0].retrait
            if type_livraison == "sur_place":
                lieu_retrait = "magasin"
                nom_client = nom_client or "Client de passage"
            elif not nom_client or nom_client.casefold() == "client de passage":
                return jsonify(success=False, message="Indiquez le client du dépôt."), 400
            elif lieu_retrait not in ("depot_principal", "depot_secondaire", "entrepot"):
                return jsonify(success=False, message="Précisez le dépôt de retrait."), 400
            if len(nom_client) > 100:
                return jsonify(success=False, message="Nom de client trop long."), 400
        # Compatibilité avec les paniers créés par la caisse précédente.
        existant = []
        if not direct or data["lignes"]:
            existant = Panier.query.options(joinedload(Panier.produit)).filter_by(
                session_id=session_id).order_by(Panier.produit_id, Panier.id).with_for_update(of=Panier).all()
        if not direct:
            panier = existant
            for item in panier:
                item.retrait = type_livraison

        # Après le verrou, une requête concurrente peut avoir déjà validé le ticket.
        if cle:
            recu = _recu(cle)
            if recu:
                if recu.empreinte != empreinte:
                    return jsonify(success=False, message="Cette référence a déjà servi."), 409
                return current_app.response_class(recu.ticket, mimetype="application/json")
        if "lignes" in data:
            actuel = [[x.id, x.produit_id, x.quantite, int(x.prix * 100)] for x in existant]
            if data["lignes"] != actuel:
                return jsonify(success=False, message="Panier modifié. Rechargez la caisse."), 409

        if not panier:
            return jsonify({
                'success': False,
                'message': 'Le panier est vide.'
            }), 400
        
        if any(item.quantite <= 0 for item in panier):
            return jsonify(success=False, message="Quantité invalide."), 400
        lignes = {item.id: (Decimal(str(item.prix)) * item.quantite).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP) for item in panier}
        total = sum(lignes.values())
        try:
            montant_total = montant_decimal(total)
        except ValueError:
            return jsonify(success=False, message="Total hors limite."), 400

        # Détection du type de paiement
        paiement_credit = (paiement_type == 'credit')
        a_ete_en_credit = paiement_credit
        montant_credit = 0
        
        if paiement_credit:
            if montant_cash < 0 or montant_cash > montant_total + EPSILON_MONTANT:
                return jsonify({
                    'success': False,
                    'message': 'Le montant en cash doit être entre 0 et le montant total.'
                }), 400
            montant_cash = min(montant_cash, montant_total)
            montant_credit = total - montant_cash
        else:
            montant_cash = montant_total

        depot = [i for i in panier if i.retrait == "depot"]
        magasin = [i for i in panier if i.retrait == "sur_place"]
        if depot:
            try:
                stocks.verifier_depot((i.produit_id, i.quantite) for i in depot)
            except ValueError as erreur:
                db.session.rollback()
                return jsonify(success=False, message=str(erreur)), 400

        if magasin:
            # Un seul UPDATE conditionnel, y compris pour plusieurs lignes du même article.
            besoin = {}
            for item in magasin:
                besoin[item.produit_id] = besoin.get(item.produit_id, 0) + item.quantite
            qte = case(besoin, value=Produits.id)
            nb = Produits.query.filter(Produits.id.in_(besoin.keys()),
                Produits.quantite >= qte).update(
                    {Produits.quantite: Produits.quantite - qte}, synchronize_session=False)
            if nb != len(besoin):
                db.session.rollback()
                return jsonify(success=False, message="Stock MAGASIN insuffisant."), 400

        # ========== CRÉATION DE LA FACTURE ==========
        nouvelle_facture = Factures(
            client_id=client_id,
            nom_client=nom_client,
            montant_total=montant_total,
            paiement_credit=paiement_credit,
            a_ete_en_credit=a_ete_en_credit,
            montant_cash=montant_cash,
            montant_credit=montant_credit,
            type_livraison=type_livraison,
            lieu_retrait=lieu_retrait,
            vendeur_id=current_user.id
        )
        db.session.add(nouvelle_facture)
        db.session.flush()
        facture_id = nouvelle_facture.id
        
        # ========== CRÉATION DES VENTES ==========
        lignes_ticket = []
        for item in panier:
            produit = item.produit
            if produit is None:
                db.session.rollback()
                return jsonify(success=False, message="Produit introuvable."), 404
            
            if item.retrait == 'sur_place':
                # Enregistrer la transaction
                transaction = TransactionsProduit(
                    produit_id=produit.id,
                    type='sortie',
                    quantite=item.quantite,
                    description=f"Vente sur place facture #{facture_id} à {nom_client}"
                )
                db.session.add(transaction)
            else:
                # Livraison dépôt : le stock sera déduit à la livraison, mais on refuse
                # dès maintenant une commande que le dépôt ne pourra pas honorer
                if (produit.quantite_depot or 0) < item.quantite:
                    db.session.rollback()
                    return jsonify({
                        'success': False,
                        'message': f'Stock DÉPÔT insuffisant pour {produit.nom}! Stock: {produit.quantite_depot or 0}'
                    }), 400

            # Créer la vente
            nouvelle_vente = Ventes(
                produit_id=item.produit_id,
                facture_id=facture_id,
                retrait_depot=item.retrait == "depot",
                quantite=item.quantite,
                montant_total=lignes[item.id],
                prix_achat_unitaire=produit.prix_achat,
                prix_catalogue_unitaire=produit.prix
            )
            db.session.add(nouvelle_vente)
            lignes_ticket.append((nouvelle_vente, produit.nom))
        
        # ========== CRÉATION DE LA LIVRAISON SI NÉCESSAIRE ==========
        livraison_info = None
        if depot:
            nouvelle_livraison = LivraisonDepot(
                facture_id=facture_id,
                vendeur_id=current_user.id,
                lieu_retrait=lieu_retrait,
                statut='en_attente'
            )
            db.session.add(nouvelle_livraison)
            db.session.flush()
            livraison_info = {
                'id': nouvelle_livraison.id,
                'statut': nouvelle_livraison.statut
            }
        
        # ========== ENREGISTRER LE PAIEMENT SI CRÉDIT ==========
        if paiement_credit and montant_cash > 0:
            premier_paiement = Paiements(
                facture_id=facture_id,
                montant=montant_cash,
                mode_paiement='cash',
                description=f"Paiement initial pour facture crédit #{facture_id}"
            )
            db.session.add(premier_paiement)

        # ========== ENCAISSEMENT EN CAISSE ==========
        # Vente comptant : tout le montant ; vente à crédit : l'acompte versé
        _ecrire_tresorerie('cash', 'entree', montant_cash,
                           f"Vente facture #{facture_id} - {nom_client or 'client'}", facture_id)
        
        # Une seconde validation du même panier doit annuler toute la vente.
        if existant:
            supprimees = Panier.query.filter_by(session_id=session_id).filter(
                Panier.id.in_([item.id for item in existant])).delete(synchronize_session=False)
            if supprimees != len(existant):
                db.session.rollback()
                return jsonify(success=False, message="Panier modifié. Actualisez la page."), 409

        # Préparer le ticket avant expiration des objets au commit, sans relire la vente.
        ventes_data = []
        for vente, nom_produit in lignes_ticket:
            ventes_data.append({
                'produit_nom': nom_produit,
                'produit_id': vente.produit_id,
                'retrait': 'depot' if vente.retrait_depot else 'sur_place',
                'quantite': vente.quantite,
                'prix_unitaire': float(vente.montant_total / vente.quantite) if vente.quantite > 0 else 0,
                'prix_catalogue': float(vente.prix_catalogue_unitaire or 0),
                'remise': float(vente.remise),
                'montant_total': float(vente.montant_total)
            })
        
        response_data = {
            'success': True,
            'message': f'Vente #{facture_id} enregistrée avec succès!',
            'facture': {
                'id': facture_id,
                'nom_client': nom_client,
                'montant_total': montant_total,
                'paiement_credit': paiement_credit,
                'montant_cash': montant_cash,
                'montant_credit': montant_credit,
                'type_livraison': type_livraison,
                'lieu_retrait': lieu_retrait,
                'date_facture': nouvelle_facture.date_facture.strftime('%d/%m/%Y %H:%M'),
                'vendeur': f"{current_user.firstname or ''} {current_user.lastname or ''}".strip() or current_user.email,
                'remise_totale': round(sum(v['remise'] for v in ventes_data), 2)
            },
            'ventes': ventes_data,
            'livraison_info': livraison_info
        }
        
        # Message personnalisé selon le type
        if paiement_credit:
            if depot:
                response_data['message'] = f'Vente crédit #{facture_id} enregistrée! Commande à préparer au dépôt.'
            else:
                response_data['message'] = f'Vente crédit #{facture_id} enregistrée avec succès!'
        else:
            if depot:
                response_data['message'] = f'Vente comptant #{facture_id} enregistrée! Commande à préparer au dépôt.'
            else:
                response_data['message'] = f'Vente comptant #{facture_id} enregistrée avec succès!'
        
        resultat = jsonify(response_data)
        if cle:
            db.session.add(RecuVente(boutique_id=g.site_id, vendeur_id=current_user.id,
                                     cle=cle, empreinte=empreinte, ticket=resultat.get_data(as_text=True)))
        db.session.commit()
        return resultat
    except Exception:
        db.session.rollback()
        logger.exception("Erreur à la validation de vente")
        return jsonify(success=False, message="Confirmation indisponible. Vérifiez la vente."), 503


# ==================== MODIFIER LA ROUTE VENTES EXISTANTE ====================

@bp.route('/ventes', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def ventes():
    session_id = request.cookies.get("session_id")
    panier, _ = _panier_json(session_id)
    produits = [dict(id=pid, nom=nom, code=code, prix=str(prix), magasin=mag or 0,
                     depot=max(0, (dep or 0) - reserve))
                for pid, nom, code, prix, mag, dep, reserve in db.session.query(
                    Produits.id, Produits.nom, Produits.code_barres, Produits.prix,
                    Produits.quantite, Produits.quantite_depot, stocks.reserve_produit()
                ).order_by(Produits.nom, Produits.id)]
    clients = [dict(id=i, nom=n) for i,n in db.session.query(Clients.id, Clients.nom).order_by(Clients.nom)]
    response = make_response(render_template("ventes_ajax.html", caisse=dict(
        produits=produits, clients=clients, panier=panier)))
    if not session_id:
        response.set_cookie("session_id", str(uuid.uuid4()), max_age=60*60*24*7, httponly=True,
                            secure=current_app.config["SESSION_COOKIE_SECURE"], samesite="Lax")
    response.headers["Cache-Control"] = "private, no-store"
    return response

# ==================== ROUTES DE FACTURES ====================



@bp.route('/factures/<int:id>', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def details_facture(id):
    facture = Factures.query.options(joinedload(Factures.vendeur)).filter_by(id=id).first_or_404()
    ventes = Ventes.query.options(joinedload(Ventes.produit)).filter_by(facture_id=id).all()
    
    # Récupérer les infos de livraison si elles existent
    livraison_info = None
    if facture.type_livraison in ('depot', 'mixte'):
        livraison_info = LivraisonDepot.query.filter_by(facture_id=facture.id).first()
    
    # Le template details_facture.html n'existe pas : on affiche la facture imprimable
    return render_template('imprimer_facture.html', facture=facture, ventes=ventes, livraison_info=livraison_info)

@bp.route('/factures/<int:id>/details.json')
@login_required
@permission_required('gestion_ventes')
def details_facture_json(id):
    facture = Factures.query.options(joinedload(Factures.vendeur)).filter_by(id=id).first_or_404()
    ventes = Ventes.query.options(joinedload(Ventes.produit)).filter_by(facture_id=id).all()
    
    now = datetime.utcnow()
    annulation_possible = False
    if not facture.annulee and facture.date_facture:
        elapsed = now - facture.date_facture
        annulation_possible = elapsed.total_seconds() <= 4 * 3600

    facture_data = {
        'id': facture.id,
        'nom_client': facture.nom_client,
        'montant_total': float(facture.montant_total),
        'date_facture': facture.date_facture.strftime('%d/%m/%Y %H:%M'),
        'date_facture_iso': facture.date_facture.isoformat(),
        'paiement_credit': facture.paiement_credit,
        'montant_cash': float(facture.montant_cash),
        'montant_credit': float(facture.montant_credit),
        'type_livraison': facture.type_livraison,
        'lieu_retrait': facture.lieu_retrait,
        'annulee': facture.annulee,
        'annulation_possible': annulation_possible,
        'vendeur': ((f"{facture.vendeur.firstname or ''} {facture.vendeur.lastname or ''}".strip() or facture.vendeur.email)
                    if facture.vendeur else None),
        'remise_totale': float(sum(v.remise for v in ventes))
    }
    
    ventes_data = []
    for vente in ventes:
        ventes_data.append({
            'produit_id': vente.produit_id,
            'retrait': 'depot' if facture.type_livraison == 'depot' or (
                facture.type_livraison == 'mixte' and vente.retrait_depot) else 'sur_place',
            'produit_nom': vente.produit.nom if vente.produit else 'Produit supprimé',
            'remise': float(vente.remise),
            'quantite': vente.quantite,
            'prix_unitaire': float(vente.montant_total / vente.quantite) if vente.quantite > 0 else 0,
            'montant_total': float(vente.montant_total)
        })
    
    return jsonify({
        'facture': facture_data,
        'ventes': ventes_data
    })


@bp.route('/factures/<int:facture_id>/annuler', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def annuler_facture(facture_id):
    """Annule une facture et effectue les opérations inverses (restauration stock, suppression ventes/bénéfices, remboursement paiements, mise à jour livraison)."""
    try:
        facture = Factures.query.filter_by(id=facture_id).with_for_update().first_or_404()

        if facture.annulee:
            flash(f"La facture #{facture_id} est déjà annulée.", "warning")
            return redirect(url_for('routes.factures'))

        # Vérifier la limite de 4 heures
        if facture.date_facture:
            elapsed_hours = (datetime.utcnow() - facture.date_facture).total_seconds() / 3600.0
            if elapsed_hours > 4:
                flash(f"La facture #{facture_id} ne peut plus être annulée après 4 heures.", "danger")
                return redirect(url_for('routes.factures'))

        # Démarrer une transaction
        db.session.begin_nested()

        # Récupérer les ventes liées
        ventes = Ventes.query.filter_by(facture_id=facture_id).all()
        vente_ids = [v.id for v in ventes]
        livraison = LivraisonDepot.query.filter_by(facture_id=facture_id).with_for_update().first()
        remises = _cumuls_depot(livraison.id) if livraison and livraison.statut == "partielle" else {}

        # Restaurer le stock et supprimer les bénéfices
        for vente in ventes:
            produit = Produits.query.filter_by(id=vente.produit_id).with_for_update().first_or_404()
            retour = vente.quantite if livraison and livraison.statut == "livree" else remises.get(vente.id, 0)
            au_depot = facture.type_livraison == "depot" or (
                facture.type_livraison == "mixte" and vente.retrait_depot)
            if au_depot and not retour:
                continue  # rien à restaurer : le stock dépôt n'avait pas bougé
            if not au_depot:
                produit.quantite += vente.quantite
                transaction = TransactionsProduit(
                    produit_id=produit.id,
                    type='entree',
                    quantite=vente.quantite,
                    description=f"Annulation facture #{facture_id}"
                )
                db.session.add(transaction)
            else:
                produit.quantite_depot += retour
                transaction_depot = TransactionDepot(
                    produit_id=produit.id,
                    type_transaction='entree',
                    quantite=retour,
                    description=f"Annulation facture #{facture_id}"
                )
                db.session.add(transaction_depot)

        # Supprimer tous les bénéfices liés aux ventes
        if vente_ids:
            Benefices.query.filter(Benefices.vente_id.in_(vente_ids)).delete(synchronize_session=False)

        # Supprimer les ventes
        Ventes.query.filter_by(facture_id=facture_id).delete(synchronize_session=False)
        # Les bons restent consultables avec la mention annulée.
        if livraison:
            livraison.statut = 'annulee'
            livraison.date_preparation = None
            livraison.date_livree = None

        # Rendre au client ce qui avait été encaissé automatiquement pour cette facture
        # (les factures antérieures à la liaison avec la caisse n'ont rien à inverser)
        net_caisse, net_banque = _soldes_tresorerie_facture(facture_id)
        _ecrire_tresorerie('cash', 'sortie', net_caisse, f"Remboursement annulation facture #{facture_id}", facture_id)
        _ecrire_tresorerie('virement', 'sortie', net_banque, f"Remboursement annulation facture #{facture_id}", facture_id)

        # Marquer la facture annulée et remettre les montants à zéro
        facture.annulee = True
        facture.date_annulation = datetime.now()
        facture.montant_cash = 0
        facture.montant_credit = 0
        facture.paiement_credit = False

        db.session.commit()
        flash(f"Facture #{facture_id} annulée et opérations inversées.", "success")
    except Exception as e:
        db.session.rollback()
        logger.exception(f"ERREUR annulation facture: {e}")
        flash(f"Erreur lors de l'annulation de la facture: {e}", "danger")

    return redirect(url_for('routes.factures'))

@bp.route('/factures/modifier', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def modifier_facture():
    """Modifier complètement une facture existante (client, articles, paiement)"""
    try:
        data = request.get_json()
        
        facture_id = data['facture_id']
        nom_client = data['nom_client'].strip()
        mode_paiement = data['mode_paiement']
        montant_cash = montant_decimal(data['montant_cash'])
        type_livraison = data.get('type_livraison', 'sur_place')
        lieu_retrait = data.get('lieu_retrait', 'magasin')
        notes = data.get('notes', '')
        articles = data['articles']
        
        facture = Factures.query.filter_by(id=facture_id).with_for_update().first_or_404()

        if facture.annulee:
            return jsonify({'success': False, 'message': 'Une facture annulée ne peut pas être modifiée.'}), 400
        if type_livraison not in TYPES_LIVRAISON:
            return jsonify({'success': False, 'message': 'Type de livraison invalide.'}), 400
        if not nom_client:
            return jsonify({'success': False, 'message': 'Le nom du client est obligatoire.'}), 400
        if not articles:
            return jsonify({'success': False, 'message': 'La facture doit contenir au moins un article.'}), 400
        for article in articles:
            article['quantite'] = int(article['quantite'])
            article['montant_total'] = montant_decimal(article['montant_total'])
            if article['quantite'] <= 0 or article['montant_total'] < 0:
                return jsonify({'success': False, 'message': 'Quantités et montants doivent être positifs.'}), 400
        if montant_cash < 0:
            return jsonify({'success': False, 'message': 'Le montant cash ne peut pas être négatif.'}), 400

        if facture.type_livraison == "mixte":
            return jsonify(success=False, message="Une facture mixte ne peut pas être réécrite."), 409
        if BonDepot.query.join(BonDepot.livraison).filter(LivraisonDepot.facture_id == facture_id).first():
            return jsonify(success=False, message="Facture liée à un bon de livraison. Modification impossible."), 409
        # Récupérer les ventes existantes
        ventes_existantes = Ventes.query.filter_by(facture_id=facture_id).all()
        depot_deja_livre = _livraison_effectuee(facture_id)
        
        # Sauvegarder l'ancien état pour référence
        ancien_etat = {
            'nom_client': facture.nom_client,
            'montant_total': float(facture.montant_total),
            'paiement_credit': facture.paiement_credit,
            'montant_cash': float(facture.montant_cash),
            'montant_credit': float(facture.montant_credit),
            'type_livraison': facture.type_livraison,
            'lieu_retrait': facture.lieu_retrait,
            'ventes': [{
                'produit_id': v.produit_id,
                'quantite': v.quantite,
                'montant_total': float(v.montant_total)
            } for v in ventes_existantes]
        }
        
        # Calculer le nouveau montant total
        nouveau_montant_total = sum(article['montant_total'] for article in articles)
        
        # Calculer les nouveaux montants de paiement
        if mode_paiement == 'credit':
            if montant_cash > nouveau_montant_total + EPSILON_MONTANT:
                return jsonify({
                    'success': False,
                    'message': f'Le montant cash ({montant_cash}) ne peut pas dépasser le montant total ({nouveau_montant_total})'
                })
            
            montant_cash = min(montant_cash, nouveau_montant_total)
            nouveau_montant_credit = round(nouveau_montant_total - montant_cash, 2)
            paiement_credit = nouveau_montant_credit > 0
        else:
            montant_cash = nouveau_montant_total
            nouveau_montant_credit = 0
            paiement_credit = False
        
        # DÉBUT DE LA TRANSACTION
        db.session.begin_nested()
        
        try:
            # 1. Restaurer le stock des anciennes ventes
            for vente in ventes_existantes:
                produit = Produits.query.filter_by(id=vente.produit_id).with_for_update().first_or_404()
                
                # Vérifier le type de livraison original
                if facture.type_livraison == 'sur_place':
                    # Ajouter au stock magasin
                    produit.quantite += vente.quantite
                    
                    # Enregistrer la transaction d'annulation
                    transaction = TransactionsProduit(
                        produit_id=produit.id,
                        type='entree',
                        quantite=vente.quantite,
                        description=f"Annulation modification facture #{facture_id}"
                    )
                    db.session.add(transaction)
                elif depot_deja_livre:
                    # Ajouter au stock dépôt (seulement si la marchandise était déjà sortie)
                    produit.quantite_depot += vente.quantite
                    
                    # Enregistrer la transaction de dépôt
                    transaction_depot = TransactionDepot(
                        produit_id=produit.id,
                        type_transaction='entree',
                        quantite=vente.quantite,
                        description=f"Annulation modification facture #{facture_id}"
                    )
                    db.session.add(transaction_depot)
            
            # 2. Supprimer les anciennes ventes (et leurs bénéfices éventuels)
            anciens_ids = [v.id for v in ventes_existantes]
            if anciens_ids:
                Benefices.query.filter(Benefices.vente_id.in_(anciens_ids)).delete(synchronize_session=False)
            Ventes.query.filter_by(facture_id=facture_id).delete(synchronize_session=False)
            
            if type_livraison == 'depot':
                stocks.verifier_depot(((a['produit_id'], a['quantite']) for a in articles), facture.id)
            # 3. Ajouter les nouvelles ventes
            for article in articles:
                produit = Produits.query.filter_by(id=article['produit_id']).with_for_update().first_or_404()
                
                # Vérifier le stock selon le type de livraison
                if type_livraison == 'sur_place':
                    if produit.quantite < article['quantite']:
                        raise ValueError(f"Stock MAGASIN insuffisant pour {produit.nom}! Stock: {produit.quantite}")
                    
                    # Déduire du stock magasin
                    produit.quantite -= article['quantite']
                    
                    # Enregistrer la transaction
                    transaction = TransactionsProduit(
                        produit_id=produit.id,
                        type='sortie',
                        quantite=article['quantite'],
                        description=f"Vente modifiée facture #{facture_id} à {nom_client}"
                    )
                    db.session.add(transaction)
                else:
                    # Comme pour une nouvelle vente : on vérifie la disponibilité, la
                    # déduction du stock dépôt se fera quand la livraison sera « livree »
                    if (produit.quantite_depot or 0) < article['quantite']:
                        raise ValueError(f"Stock DÉPÔT insuffisant pour {produit.nom}! Stock: {produit.quantite_depot or 0}")
                
                # Créer la nouvelle vente
                nouvelle_vente = Ventes(
                    produit_id=article['produit_id'],
                    facture_id=facture_id,
                    quantite=article['quantite'],
                    montant_total=article['montant_total'],
                    prix_achat_unitaire=produit.prix_achat,
                    prix_catalogue_unitaire=produit.prix
                )
                db.session.add(nouvelle_vente)
            
            # 4. Ajuster la caisse de la différence encaissée (factures liées à la caisse uniquement)
            net_caisse, net_banque = _soldes_tresorerie_facture(facture_id)
            if net_caisse or net_banque:
                ecart = round(montant_cash - (facture.montant_cash or 0), 2)
                if ecart > 0:
                    _ecrire_tresorerie('cash', 'entree', ecart, f"Complément après modification facture #{facture_id}", facture_id)
                elif ecart < 0:
                    _ecrire_tresorerie('cash', 'sortie', min(-ecart, net_caisse), f"Remboursement après modification facture #{facture_id}", facture_id)

            # 5. Mettre à jour la facture
            facture.nom_client = nom_client
            facture.montant_total = nouveau_montant_total
            facture.paiement_credit = paiement_credit
            facture.montant_cash = montant_cash
            facture.montant_credit = nouveau_montant_credit
            facture.type_livraison = type_livraison
            facture.lieu_retrait = lieu_retrait
            
            # Mettre à jour le flag a_ete_en_credit
            if paiement_credit:
                facture.a_ete_en_credit = True
            
            # Ajouter des notes si fournies
            if notes:
                # Vous pourriez stocker cela dans un champ séparé ou dans une table d'historique
                pass
            
            # 6. Mettre à jour la livraison si nécessaire
            livraison = LivraisonDepot.query.filter_by(facture_id=facture_id).first()
            if type_livraison != 'depot':
                # Passage en vente sur place : la commande dépôt n'a plus lieu d'être
                if livraison and livraison.statut != 'annulee':
                    livraison.statut = 'annulee'
                    livraison.date_preparation = None
                    livraison.date_livree = None
            else:
                if livraison:
                    livraison.lieu_retrait = lieu_retrait
                    # Réinitialiser le statut : le stock a été restauré plus haut et
                    # sera de nouveau déduit à la prochaine livraison
                    if livraison.statut in ('livree', 'annulee'):
                        livraison.statut = 'en_attente'
                        livraison.date_preparation = None
                        livraison.date_livree = None
                else:
                    # Créer une nouvelle livraison
                    nouvelle_livraison = LivraisonDepot(
                        facture_id=facture_id,
                        vendeur_id=current_user.id,
                        lieu_retrait=lieu_retrait,
                        statut='en_attente'
                    )
                    db.session.add(nouvelle_livraison)
            
            # COMMIT DE LA TRANSACTION
            db.session.commit()
            
            return jsonify({
                'success': True,
                'message': f'Facture #{facture_id} modifiée avec succès!',
                'nouveau_total': nouveau_montant_total
            })
            
        except Exception as e:
            db.session.rollback()
            raise e
            
    except ValueError as e:
        return jsonify({
            'success': False,
            'message': str(e)
        }), 400
        
    except Exception as e:
        db.session.rollback()
        logger.exception(f"ERREUR modification facture: {str(e)}")
        
        return jsonify({
            'success': False,
            'message': f'Erreur lors de la modification: {str(e)}'
        }), 500
    
# ==================== ROUTES DE FACTURES CREDIT ====================

@bp.route('/factures_credit', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def factures_credit():
    return listes.credits()


@bp.route('/paiement_client', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def paiement_client():
    try:
        client_name = request.form['client_name'].strip()
        client_id = request.form.get('client_id')
        montant_paye = montant_decimal(request.form['montant_paye'])
        mode_paiement = request.form.get('mode_paiement', 'cash')
        description = request.form.get('description', 'Paiement client')

        if montant_paye <= 0:
            flash("Le montant payé doit être supérieur à 0!", "danger")
            return redirect(url_for('routes.factures_credit'))

        if client_id:
            try:
                client_id = int(client_id)
                factures = Factures.query.filter(
                    Factures.montant_credit > 0, Factures.annulee.is_not(True),
                    Factures.client_id == client_id
                ).order_by(Factures.date_facture.asc(), Factures.id).with_for_update().all()
            except ValueError:
                factures = []
        else:
            factures = Factures.query.filter(
                Factures.montant_credit > 0, Factures.annulee.is_not(True),
                func.lower(func.trim(Factures.nom_client)) == client_name.lower()
            ).order_by(Factures.date_facture.asc(), Factures.id).with_for_update().all()

        if not factures:
            flash(f"Aucune dette en crédit trouvée pour le client {client_name}.", "danger")
            return redirect(url_for('routes.factures_credit'))

        total_credit = sum(f.montant_credit for f in factures)
        if montant_paye > total_credit + EPSILON_MONTANT:
            flash("Le montant payé ne peut pas dépasser le total de la dette du client.", "danger")
            return redirect(url_for('routes.factures_credit'))

        montant_paye = min(montant_paye, total_credit)
        montant_restant = montant_paye
        created_payments = []
        while montant_restant > EPSILON_MONTANT and factures:
            facture = factures[0]
            payement_sur_facture = min(facture.montant_credit, montant_restant)
            nouveau_paiement = Paiements(
                facture_id=facture.id,
                montant=payement_sur_facture,
                mode_paiement=mode_paiement,
                description=f"{description} - paiement client {client_name}"
            )
            db.session.add(nouveau_paiement)
            db.session.flush()
            created_payments.append(nouveau_paiement.id)
            _ecrire_tresorerie(mode_paiement, 'entree', payement_sur_facture,
                               f"Remboursement crédit facture #{facture.id} - {client_name}", facture.id)

            facture.montant_cash += payement_sur_facture
            facture.montant_credit = round(facture.montant_credit - payement_sur_facture, 2)
            if facture.montant_credit <= EPSILON_MONTANT:
                facture.montant_credit = 0
                facture.paiement_credit = False
                factures.pop(0)
            montant_restant -= payement_sur_facture

        db.session.commit()
        flash(f"Paiement client {client_name} de {montant_paye:.2f} $ appliqué sur les factures en crédit.", "success")

        # Si un seul paiement a été créé, rediriger vers le reçu imprimable
        if len(created_payments) == 1:
            return redirect(url_for('routes.imprimer_recu_paiement', paiement_id=created_payments[0]))
        else:
            # Sinon, rediriger vers l'historique des paiements du client (si client connu)
            if client_id:
                return redirect(url_for('routes.historique_paiements_client', client_id=client_id))
            else:
                return redirect(url_for('routes.factures_credit'))

    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'enregistrement du paiement client: {e}", "danger")

    return redirect(url_for('routes.factures_credit'))

@bp.route('/api/clients', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def api_clients():
    clients = Clients.query.order_by(Clients.nom.asc()).all()
    return jsonify({
        'success': True,
        'clients': [
            {
                'id': client.id,
                'nom': client.nom,
                'telephone': client.telephone,
                'email': client.email,
                'adresse': client.adresse
            }
            for client in clients
        ]
    })

@bp.route('/gestion_clients', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_ventes')
def gestion_clients():
    if request.method == 'POST':
        nom = request.form.get('nom', '').strip()
        telephone = request.form.get('telephone', '').strip()
        email = request.form.get('email', '').strip()
        adresse = request.form.get('adresse', '').strip()

        if not nom:
            flash('Le nom du client est requis.', 'danger')
            return redirect(url_for('routes.gestion_clients'))

        existing_client = Clients.query.filter(func.lower(Clients.nom) == nom.lower()).first()
        if existing_client:
            flash('Un client avec ce nom existe déjà.', 'warning')
            return redirect(url_for('routes.gestion_clients'))

        nouveau_client = Clients(
            nom=nom,
            telephone=telephone or None,
            email=email or None,
            adresse=adresse or None
        )
        db.session.add(nouveau_client)
        db.session.commit()
        flash('Client fidèle ajouté avec succès.', 'success')
        return redirect(url_for('routes.gestion_clients'))

    clients = Clients.query.order_by(Clients.nom.asc()).all()
    return render_template('gestion_clients.html', clients=clients)

@bp.route('/marquer_facture_payee', methods=['POST'])
@login_required
@permission_required('gestion_ventes')
def marquer_facture_payee():
    try:
        facture_id = int(request.form['facture_id'])
        montant_paye = montant_decimal(request.form['montant_paye'])
        mode_paiement = request.form.get('mode_paiement', 'cash')
        description = request.form.get('description', 'Paiement partiel')
        
        facture = Factures.query.filter_by(id=facture_id).with_for_update().first_or_404()
        
        # Vérifier si la facture a été en crédit
        if not facture.a_ete_en_credit:
            flash("Cette facture n'a pas été en crédit!", "danger")
            return redirect(url_for('routes.factures_credit'))
        
        if facture.annulee:
            flash("Cette facture est annulée.", "danger")
            return redirect(url_for('routes.factures_credit'))

        if montant_paye > facture.montant_credit + EPSILON_MONTANT:
            flash("Le montant payé ne peut pas dépasser le montant restant!", "danger")
            return redirect(url_for('routes.factures_credit'))
        
        if montant_paye <= 0:
            flash("Le montant payé doit être supérieur à 0!", "danger")
            return redirect(url_for('routes.factures_credit'))
        
        # Enregistrer le paiement dans l'historique
        nouveau_paiement = Paiements(
            facture_id=facture_id,
            montant=montant_paye,
            mode_paiement=mode_paiement,
            description=description
        )
        db.session.add(nouveau_paiement)
        db.session.flush()
        paiement_id = nouveau_paiement.id
        
        # Mettre à jour les montants de la facture
        montant_paye = min(montant_paye, facture.montant_credit)
        nouveau_paiement.montant = montant_paye
        _ecrire_tresorerie(mode_paiement, 'entree', montant_paye,
                           f"Remboursement crédit facture #{facture_id} - {facture.nom_client}", facture_id)
        facture.montant_cash += montant_paye
        facture.montant_credit = round(facture.montant_credit - montant_paye, 2)

        # Si le crédit est entièrement payé, on peut changer paiement_credit
        if facture.montant_credit <= EPSILON_MONTANT:
            facture.montant_credit = 0
            facture.paiement_credit = False
            flash(f"Facture #{facture_id} complètement payée!", "success")
        else:
            flash(f"Paiement partiel enregistré pour la facture #{facture_id}. Reste: {facture.montant_credit:.2f} $", "warning")
        
        db.session.commit()
        
        # Après commit, rediriger vers le reçu imprimable
        return redirect(url_for('routes.imprimer_recu_paiement', paiement_id=paiement_id))
    
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'enregistrement du paiement: {e}", "danger")
    
    return redirect(url_for('routes.factures_credit'))

@bp.route('/factures/<int:facture_id>/paiements')
@login_required
@permission_required('gestion_ventes')
def historique_paiements(facture_id):
    facture = Factures.query.get_or_404(facture_id)
    paiements = Paiements.query.filter_by(facture_id=facture_id).order_by(Paiements.date_paiement.asc()).all()
    
    # Calculer le solde restant après chaque paiement
    solde = facture.montant_total
    paiements_data = []
    for paiement in paiements:
        solde -= paiement.montant
        paiements_data.append({
            'id': paiement.id,
            'montant': float(paiement.montant),
            'date_paiement': paiement.date_paiement.strftime('%d/%m/%Y %H:%M'),
            'mode_paiement': paiement.mode_paiement,
            'description': paiement.description,
            'solde': float(max(solde, 0))
        })

    # Retourner en ordre descendant pour l'affichage le plus récent en premier
    paiements_data.reverse()
    return jsonify({
        'facture': {
            'id': facture.id,
            'nom_client': facture.nom_client,
            'montant_total': float(facture.montant_total),
            'montant_credit': float(facture.montant_credit),
            'montant_cash': float(facture.montant_cash)
        },
        'paiements': paiements_data
    })

@bp.route('/paiements/<int:paiement_id>/imprimer_recu')
@login_required
@permission_required('gestion_ventes')
def imprimer_recu_paiement(paiement_id):
    paiement = Paiements.query.get_or_404(paiement_id)
    facture = paiement.facture
    ventes = Ventes.query.filter_by(facture_id=facture.id).all()
    
    return render_template('recu_paiement.html', 
                         paiement=paiement, 
                         facture=facture,
                         ventes=ventes)

@bp.route('/paiements/client/<int:client_id>')
@login_required
@permission_required('gestion_ventes')
def historique_paiements_client(client_id):
    client = Clients.query.get_or_404(client_id)
    # Récupérer toutes les factures liées au client
    factures = Factures.query.filter_by(client_id=client_id).all()
    facture_ids = [f.id for f in factures]
    paiements = Paiements.query.filter(Paiements.facture_id.in_(facture_ids)).order_by(Paiements.date_paiement.asc()).all()

    paiements_with_solde = []
    solde_par_facture = {}
    for paiement in paiements:
        facture = paiement.facture
        if facture.id not in solde_par_facture:
            solde_par_facture[facture.id] = facture.montant_total
        solde_par_facture[facture.id] -= paiement.montant
        paiements_with_solde.append({
            'id': paiement.id,
            'montant': paiement.montant,
            'date_paiement': paiement.date_paiement,
            'mode_paiement': paiement.mode_paiement,
            'description': paiement.description,
            'facture_id': paiement.facture_id,
            'solde': max(solde_par_facture[paiement.facture_id], 0)
        })

    paiements_with_solde.reverse()
    return render_template('historique_paiements_client.html', client=client, paiements=paiements_with_solde)

# ==================== ROUTES D'HISTORIQUE ====================

@bp.route('/historique_ventes')
@login_required
@permission_required('voir_historique_vente')
def historique_ventes():
    from datetime import datetime, date, timedelta
    
    # Récupérer toutes les ventes avec jointure
    ventes = Ventes.query.join(Factures).join(Produits).order_by(Factures.date_facture.desc()).all()
    
    # Calculer les statistiques de base
    today = date.today()
    start_of_week = today - timedelta(days=today.weekday())
    start_of_month = today.replace(day=1)
    
    # Compter les ventes par période (méthode simple)
    ventes_ajd = sum(1 for v in ventes if v.facture and v.facture.date_facture.date() == today)
    ventes_semaine = sum(1 for v in ventes if v.facture and v.facture.date_facture.date() >= start_of_week)
    ventes_mois = sum(1 for v in ventes if v.facture and v.facture.date_facture.date() >= start_of_month)
    
    # Calculer les montants totaux
    total_ajd = sum(v.montant_total for v in ventes if v.facture and v.facture.date_facture.date() == today)
    total_semaine = sum(v.montant_total for v in ventes if v.facture and v.facture.date_facture.date() >= start_of_week)
    total_mois = sum(v.montant_total for v in ventes if v.facture and v.facture.date_facture.date() >= start_of_month)
    total_toutes = sum(v.montant_total for v in ventes)
    
    # Préparer les données pour le template
    ventes_avec_details = []
    for vente in ventes:
        prix_unitaire = vente.montant_total / vente.quantite if vente.quantite > 0 else 0
        
        ventes_avec_details.append({
            'id': vente.id,
            'facture': vente.facture,
            'produit': vente.produit,
            'quantite': vente.quantite,
            'montant_total': vente.montant_total,
            'prix_unitaire': prix_unitaire
        })
    
    stats = {
        'ventes_ajd': ventes_ajd,
        'ventes_semaine': ventes_semaine,
        'ventes_mois': ventes_mois,
        'total_ajd': total_ajd,
        'total_semaine': total_semaine,
        'total_mois': total_mois,
        'total_toutes': total_toutes
    }
    
    return render_template(
        'historique_ventes.html', 
        ventes=ventes_avec_details,
        stats=stats,
        current_time=datetime.now()
    )
# ==================== ROUTE POUR LISTER TOUTES LES FACTURES ====================

@bp.route('/factures', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def factures():
    return listes.historique(False)


@bp.route('/factures_annulees', methods=['GET'])
@login_required
@permission_required('gestion_ventes')
def factures_annulees():
    return listes.historique(True)


# ==================== ROUTES DE DÉPENSES ====================

@bp.route('/depenses_ordinaires')
@login_required
@permission_required('gestion_depenses_ordinaires')
def gestion_depenses_ordinaires():
    depenses_ordinaires = Depenses.query.filter_by(est_recurrente=False).order_by(Depenses.date_depense.desc()).all()
    return render_template('gestion_depenses_ordinaires.html', depenses=depenses_ordinaires)

@bp.route('/depenses_recurrentes')
@login_required
@permission_required('gestion_depenses_recurrentes')
def gestion_depenses_recurrentes():
    depenses_recurrentes = Depenses.query.filter_by(est_recurrente=True).order_by(Depenses.date_depense.desc()).all()
    return render_template('gestion_depenses_recurrentes.html', depenses=depenses_recurrentes)

def _payer_depense(depense, ancien=0, supprimer=False):
    """Seul l'écart est enregistré, les écritures historiques sont conservées."""
    if not supprimer and depense.montant <= 0:
        raise ValueError("Montant positif obligatoire.")
    if not depense.compte:
        return
    droits = {"caisse": "gestion_caise", "banque": "gestion_banque"}
    if depense.compte not in droits or not current_user.has_permission(droits[depense.compte]):
        raise ValueError("Compte non autorisé.")
    db.session.flush()
    ecart = (0 if supprimer else depense.montant) - ancien
    if ecart:
        libelle = "Dépense" if ecart > 0 else "Reprise de dépense"
        _ecrire_tresorerie("cash" if depense.compte == "caisse" else "virement",
                           "sortie" if ecart > 0 else "entree", abs(ecart),
                           f"{libelle} #{depense.id} · {depense.description}"[:200], None)


@bp.route('/ajouter_depense', methods=['POST'])
@login_required
@permission_required('gestion_depenses_ordinaires')
def ajouter_depense():
    try:
        description = request.form['description']
        montant = montant_decimal(request.form['montant'])
        categorie = request.form.get('categorie', '')
        est_recurrente = 'est_recurrente' in request.form
        frequence_recurrence = request.form.get('frequence_recurrence', None) if est_recurrente else None

        nouvelle_depense = Depenses(
            description=description,
            montant=montant,
            categorie=categorie,
            est_recurrente=est_recurrente,
            frequence_recurrence=frequence_recurrence
        )
        nouvelle_depense.compte = request.form.get("compte") or None
        db.session.add(nouvelle_depense)
        _payer_depense(nouvelle_depense)
        db.session.commit()
        flash("Dépense ajoutée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout de la dépense: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_ordinaires'))

@bp.route('/modifier_depense/<int:id>', methods=['POST'])
@login_required
@permission_required('gestion_depenses_ordinaires')
def modifier_depense(id):
    depense = Depenses.query.filter_by(id=id, est_recurrente=False).with_for_update().first_or_404()
    try:
        ancien = depense.montant
        depense.description = request.form['description']
        depense.montant = montant_decimal(request.form['montant'])
        depense.categorie = request.form.get('categorie', '')
        depense.est_recurrente = 'est_recurrente' in request.form
        depense.frequence_recurrence = request.form.get('frequence_recurrence', None) if depense.est_recurrente else None
        _payer_depense(depense, ancien)
        db.session.commit()
        flash("Dépense modifiée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la modification de la dépense: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_ordinaires'))

@bp.route('/supprimer_depense', methods=['POST'])
@login_required
@permission_required('gestion_depenses_ordinaires')
def supprimer_depense():
    id = request.form['idDel']
    depense = Depenses.query.filter_by(id=id, est_recurrente=False).with_for_update().first_or_404()
    try:
        _payer_depense(depense, depense.montant, supprimer=True)
        db.session.delete(depense)
        db.session.commit()
        flash("Dépense supprimée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la suppression de la dépense: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_ordinaires'))

@bp.route('/ajouter_depense_recurrente', methods=['POST'])
@login_required
@permission_required('gestion_depenses_recurrentes')
def ajouter_depense_recurrente():
    try:
        description = request.form['description']
        montant = montant_decimal(request.form['montant'])
        categorie = request.form.get('categorie', '')
        frequence_recurrence = request.form.get('frequence_recurrence', None)

        nouvelle_depense = Depenses(
            description=description,
            montant=montant,
            categorie=categorie,
            est_recurrente=True,
            frequence_recurrence=frequence_recurrence
        )
        nouvelle_depense.compte = request.form.get("compte") or None
        db.session.add(nouvelle_depense)
        _payer_depense(nouvelle_depense)
        db.session.commit()
        flash("Dépense récurrente ajoutée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout de la dépense récurrente: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_recurrentes'))

@bp.route('/modifier_depense_recurrente/<int:id>', methods=['POST'])
@login_required
@permission_required('gestion_depenses_recurrentes')
def modifier_depense_recurrente(id):
    depense = Depenses.query.filter_by(id=id, est_recurrente=True).with_for_update().first_or_404()
    try:
        ancien = depense.montant
        depense.description = request.form['description']
        depense.montant = montant_decimal(request.form['montant'])
        depense.categorie = request.form.get('categorie', '')
        depense.frequence_recurrence = request.form.get('frequence_recurrence', None)
        _payer_depense(depense, ancien)
        db.session.commit()
        flash("Dépense récurrente modifiée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la modification de la dépense récurrente: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_recurrentes'))

@bp.route('/supprimer_depense_recurrente', methods=['POST'])
@login_required
@permission_required('gestion_depenses_recurrentes')
def supprimer_depense_recurrente():
    id = request.form['idDel']
    depense = Depenses.query.filter_by(id=id, est_recurrente=True).with_for_update().first_or_404()
    try:
        _payer_depense(depense, depense.montant, supprimer=True)
        db.session.delete(depense)
        db.session.commit()
        flash("Dépense récurrente supprimée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la suppression de la dépense récurrente: {e}", "danger")
    return redirect(url_for('routes.gestion_depenses_recurrentes'))

# ==================== ROUTES DE BÉNÉFICES ====================

@bp.route('/benefices')
@login_required
@permission_required('voir_benefice')
def gestion_benefices():
    date_debut = request.args.get('date_debut')
    date_fin = request.args.get('date_fin')

    if not date_debut or not date_fin:
        aujourd_hui = datetime.now().strftime('%Y-%m-%d')
        date_debut = aujourd_hui
        date_fin = aujourd_hui

    # Prix d'achat figé au moment de la vente ; à défaut (ventes antérieures),
    # prix d'achat actuel du produit
    cout_unitaire = func.coalesce(Ventes.prix_achat_unitaire, Produits.prix_achat)

    from .rapports import minuit_utc
    date_debut_obj = minuit_utc(datetime.strptime(date_debut, '%Y-%m-%d').date())
    date_fin_obj = minuit_utc(datetime.strptime(date_fin, '%Y-%m-%d').date() + timedelta(days=1))

    query_ventes = db.session.query(
        Produits.nom,
        Factures.date_facture.label('date_facture'),
        db.func.sum(Ventes.quantite).label('quantite_vendue'),
        db.func.sum(Ventes.montant_total).label('montant_ventes'),
        db.func.sum(Ventes.quantite * cout_unitaire).label('cout_achat'),
        db.func.sum(Ventes.montant_total - (Ventes.quantite * cout_unitaire)).label('benefice')
    ).join(Produits, Ventes.produit_id == Produits.id) \
     .join(Factures, Ventes.facture_id == Factures.id)

    query_ventes = query_ventes.filter(Factures.date_facture >= date_debut_obj) \
                               .filter(Factures.date_facture < date_fin_obj)

    benefices_par_produit = query_ventes.group_by(Produits.nom, Factures.date_facture).all()

    total_ventes = db.session.query(db.func.sum(Ventes.montant_total)) \
        .join(Factures, Ventes.facture_id == Factures.id) \
        .filter(Factures.date_facture >= date_debut_obj) \
        .filter(Factures.date_facture < date_fin_obj) \
        .scalar() or 0

    total_couts = db.session.query(
        db.func.sum(Ventes.quantite * cout_unitaire)
    ).join(Produits, Ventes.produit_id == Produits.id) \
        .join(Factures, Ventes.facture_id == Factures.id) \
        .filter(Factures.date_facture >= date_debut_obj) \
        .filter(Factures.date_facture < date_fin_obj) \
        .scalar() or 0

    benefice_brut = total_ventes - total_couts

    total_depenses = db.session.query(db.func.sum(Depenses.montant)) \
        .filter(Depenses.date_depense >= date_debut_obj) \
        .filter(Depenses.date_depense < date_fin_obj) \
        .scalar() or 0

    benefice_net = benefice_brut - total_depenses

    return render_template(
        'gestion_benefices.html',
        total_ventes=total_ventes,
        total_couts=total_couts,
        benefice_brut=benefice_brut,
        total_depenses=total_depenses,
        benefice_net=benefice_net,
        benefices_par_produit=benefices_par_produit,
        date_debut=date_debut,
        date_fin=date_fin
    )

# ==================== ROUTES DE DÉPÔT ====================

@bp.route('/gestion_transactions_depot')
@login_required
@permission_required('gestion_depot')
def gestion_transactions_depot():
    return listes.mouvements(depot=True)


@bp.route('/ajouter_transaction_depot', methods=['POST'])
@login_required
@permission_required('gestion_depot')
def ajouter_transaction_depot():
    try:
        produit_id = int(request.form['produit_id'])
        quantite = int(request.form['quantite'])
        type_transaction = request.form['type_transaction']
        description = request.form.get('description', '')

        produit = Produits.query.get_or_404(produit_id)

        if quantite <= 0:
            flash("La quantité doit être supérieure à 0.", "danger")
            return redirect(url_for('routes.gestion_transactions_depot'))

        if type_transaction not in ('entree', 'sortie'):
            flash("Type de transaction invalide.", "danger")
            return redirect(url_for('routes.gestion_transactions_depot'))
        if type_transaction == 'sortie':
            stocks.verifier_depot([(produit_id, quantite)])
        colonne = Produits.quantite_depot
        variation = quantite if type_transaction == 'entree' else -quantite
        stock = func.coalesce(colonne, 0)
        if not Produits.query.filter(Produits.id == produit_id, stock + variation >= 0).update(
                {colonne: stock + variation}, synchronize_session=False):
            db.session.rollback()
            flash("Quantité insuffisante en stock.", "danger")
            return redirect(url_for('routes.gestion_transactions_depot'))

        nouvelle_transaction = TransactionDepot(
            produit_id=produit_id,
            quantite=quantite,
            type_transaction=type_transaction,
            description=description
        )
        db.session.add(nouvelle_transaction)
        db.session.commit()
        flash("Transaction de dépôt ajoutée avec succès!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout de la transaction de dépôt: {e}", "danger")
    return redirect(url_for('routes.gestion_transactions_depot'))

# ==================== ROUTES DE STOCK ====================

@bp.route('/inventaire', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_produits')
@permission_required('gestion_depot')
def inventaire():
    if request.method == "POST":
        try:
            flash(stocks.mouvement(request.form), "success")
        except (ValueError, KeyError) as erreur:
            db.session.rollback()
            flash(str(erreur), "danger")
        return redirect(url_for("routes.inventaire"), code=303)
    produits = Produits.query.order_by(Produits.nom).all()
    historique = []
    selection = request.args.get("produit", type=int)
    for modele, lieu in [(TransactionsProduit, "Magasin"), (TransactionDepot, "Dépôt")]:
        requete = modele.query
        if selection:
            requete = requete.filter_by(produit_id=selection)
        for m in requete.order_by(modele.date_transaction.desc(), modele.id.desc()).limit(50):
            sens = m.type if lieu == "Magasin" else m.type_transaction
            historique.append((m.date_transaction, lieu, sens, m))
    historique.sort(key=lambda ligne: ligne[0], reverse=True)
    return render_template("inventaire.html", produits=produits, reserves=stocks.reservations(),
                           historique=historique[:50], selection=selection)


@bp.route('/stock_depot')
@login_required
@permission_required('voir_stock_depot')
def stock_depot():
    produits = Produits.query.all()
    return render_template('stock_depot.html', produits=produits)

@bp.route('/stock_boutique')
@login_required
@permission_required('voir_stock_boutique')
def stock_boutique():
    produits = Produits.query.all()
    return render_template('stock_boutique.html', produits=produits)

@bp.route('/stock_global')
@login_required
@permission_required('voir_stock_globale')
def stock_global():
    produits = Produits.query.all()
    
    cout_total_global = 0
    cout_global_depot = 0
    cout_global_magasin = 0 
    produits_avec_cout = []
    
    for produit in produits:
        cout_total_produit = (produit.quantite + produit.quantite_depot) * produit.prix_achat
        cout_total_magasin = produit.quantite * produit.prix_achat
        cout_total_depot = produit.quantite_depot * produit.prix_achat
        cout_total_global += cout_total_produit
        cout_global_magasin += cout_total_magasin
        cout_global_depot += cout_total_depot
        produits_avec_cout.append({
            'produit': {
                'id': produit.id,
                'nom': produit.nom,
                'quantite': produit.quantite,
                'quantite_depot': produit.quantite_depot,
                'prix_achat': produit.prix_achat,
                'prix': produit.prix,
                'seuil': produit.seuil,
                'en_route': produit.en_route or 0,
                'description': produit.description,
            },
            'cout_total': cout_total_produit
        })
    
    return render_template('stock_global.html', 
                         produits_avec_cout=produits_avec_cout, 
                         cout_total_global=cout_total_global,
                         cout_global_magasin=cout_global_magasin,
                         cout_global_depot=cout_global_depot)

# ==================== ROUTES DE CAISSE ====================

@bp.route('/gestion_caisse', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_caise')
def gestion_caisse():
    if request.method == 'POST':
        try:
            type_transaction = request.form['type_transaction']
            montant = montant_decimal(request.form['montant'])
            description = request.form.get('description', '')

            if type_transaction not in ('entree', 'sortie') or montant <= 0:
                raise ValueError("Type de transaction invalide ou montant non positif.")

            nouvelle_transaction = Caisse(
                type_transaction=type_transaction,
                montant=montant,
                description=description,
                date_transaction=datetime.now()
            )
            db.session.add(nouvelle_transaction)
            db.session.commit()
            flash("Transaction ajoutée avec succès!", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Erreur lors de l'ajout de la transaction: {e}", "danger")
        return redirect(url_for('routes.gestion_caisse'))

    transactions = Caisse.query.order_by(Caisse.date_transaction.desc()).all()
    solde = sum(t.montant if t.type_transaction == 'entree' else -t.montant for t in transactions)

    return render_template('gestion_caisse.html', transactions=transactions, solde=solde)

# ==================== ROUTES DE BANQUE ====================

@bp.route('/gestion_compte_bancaire', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_banque')
def gestion_compte_bancaire():
    if request.method == 'POST':
        try:
            type_transaction = request.form['type_transaction']
            montant = montant_decimal(request.form['montant'])
            description = request.form.get('description', '')

            if type_transaction not in ('depot', 'retrait') or montant <= 0:
                raise ValueError("Type de transaction invalide ou montant non positif.")

            nouvelle_transaction = CompteBancaire(
                type_transaction=type_transaction,
                montant=montant,
                description=description,
                date_transaction=datetime.now()
            )
            db.session.add(nouvelle_transaction)
            db.session.commit()
            flash("Transaction bancaire ajoutée avec succès!", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Erreur lors de l'ajout de la transaction bancaire: {e}", "danger")
        return redirect(url_for('routes.gestion_compte_bancaire'))

    transactions = CompteBancaire.query.order_by(CompteBancaire.date_transaction.desc()).all()
    solde = sum(t.montant if t.type_transaction == 'depot' else -t.montant for t in transactions)

    return render_template('gestion_compte_bancaire.html', transactions=transactions, solde=solde)

# ==================== ROUTES D'UTILISATEURS ====================

DEFAULT_ROLE_PERMISSIONS = {
    'admin': [
        'gestion_utilisateurs', 'gestion_produits', 'gestion_ventes', 'gestion_banque', 'gestion_caise', 
        'gestion_depot', 'voir_stock_depot', 'voir_stock_boutique', 'voir_stock_globale', 'voir_benefice', 
        'gestion_depenses_ordinaires', 'gestion_depenses_recurrentes', 'voir_historique_vente', 
        'gestion_transactions_stock_boutique', 'gestion_livraisons'  # NOUVEAU
    ],
    'Financier': [
        'gestion_banque', 'gestion_caise', 'gestion_depenses_ordinaires', 'voir_historique_vente'
    ],
    'Amagasinier': [
        'gestion_depot', 'voir_stock_depot', 'voir_stock_boutique', 'gestion_livraisons'  # NOUVEAU
    ],
    'vendeur': [
        'voir_stock_depot', 'voir_stock_boutique', 'gestion_ventes', 'voir_historique_vente', 'gestion_transactions_stock_boutique'
    ],
}

@bp.route('/gestion_utilisateurs', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_utilisateurs')
def gestion_utilisateurs():
    from .models import Appareil, Affectation, Operation
    from flask import abort
    from .reseau import DROITS
    if not current_user.gere_equipe():
        abort(403)

    reseau = current_user.is_admin()
    equipe = User.query
    roles = set(DEFAULT_ROLE_PERMISSIONS) | {'admin_boutique'}
    if not reseau:
        roles -= {'admin', 'admin_boutique'}
        # Une réinitialisation de mot de passe toucherait aussi les autres sites.
        equipe = equipe.filter(User.boutique_id == g.site_id, User.role.in_(roles),
            ~db.session.query(Affectation).filter(Affectation.utilisateur_id == User.id).exists())
    all_permissions = list(DROITS)

    if request.method == 'POST':
        ajout = 'ajouter_utilisateur' in request.form
        if ajout or 'modifier_utilisateur' in request.form:
            role = request.form.get('role')
            if role not in roles:
                abort(403)
            email = request.form.get('email', '').strip()
            if not email or (ajout and not request.form.get('password')):
                abort(400)
            permissions = (all_permissions if role == 'admin_boutique'
                           else DEFAULT_ROLE_PERMISSIONS[role])
        if ajout:
            principale = request.form.get('boutique_id', g.site_id, type=int)
            if principale not in g.sites:
                abort(403)
        else:
            user = equipe.filter(User.id == request.form.get('user_id', type=int)).with_for_update().first()
            if user is None:
                abort(403)
            if 'modifier_permissions' in request.form and (
                    user.gere_equipe() or set(request.form.getlist('permissions')) - set(all_permissions)):
                abort(403)

        if 'ajouter_utilisateur' in request.form:
            try:
                password = request.form['password']
                firstname = request.form['firstname']
                lastname = request.form['lastname']
                photo = request.files.get('photo')

                if User.query.filter(func.lower(User.email) == email.lower()).first():
                    flash("Cet email est déjà enregistré.", 'danger')
                else:
                    new_user = User(
                        boutique_id=principale,
                        email=email,
                        firstname=firstname,
                        lastname=lastname,
                        role=role,
                        permissions=permissions
                    )
                    new_user.set_password(password)

                    if photo and photo.filename != '':
                        new_user.photo = _sauver_photo(photo)

                    db.session.add(new_user)
                    db.session.commit()
                    flash("Utilisateur ajouté avec succès!", 'success')
            except Exception as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, ValueError) else "Impossible d’enregistrer cette action.", 'danger')

        elif 'modifier_utilisateur' in request.form:
            try:

                if User.query.filter(func.lower(User.email) == email.lower(), User.id != user.id).first():
                    raise ValueError("Cet email est déjà enregistré.")
                user.email = email
                user.firstname = request.form['firstname']
                user.lastname = request.form['lastname']
                if user.is_admin() and request.form['role'] != 'admin' and User.query.filter_by(role='admin').count() <= 1:
                    raise ValueError("Le dernier administrateur doit conserver son rôle.")
                if user.id != current_user.id:
                    Appareil.query.filter_by(utilisateur_id=user.id).update({"revoque": True})
                if role == 'admin_boutique':
                    Affectation.query.filter_by(utilisateur_id=user.id).delete()
                user.role = role
                user.permissions = permissions

                if request.form['password']:
                    user.set_password(request.form['password'])

                photo = request.files.get('photo')
                if photo and photo.filename != '':
                    nouvelle_photo = _sauver_photo(photo)
                    _supprimer_photo(user.photo)
                    user.photo = nouvelle_photo

                db.session.commit()
                flash("Utilisateur modifié avec succès!", 'success')
            except Exception as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, ValueError) else "Impossible d’enregistrer cette action.", 'danger')

        elif 'supprimer_utilisateur' in request.form:
            try:

                if user.id == current_user.id:
                    raise ValueError("Vous ne pouvez pas supprimer votre propre compte.")
                if user.is_admin() and User.query.filter_by(role='admin').count() <= 1:
                    raise ValueError("Impossible de supprimer le dernier administrateur.")

                if Operation.query.filter_by(utilisateur_id=user.id).first() or db.session.connection().execute(
                        db.select(Factures.__table__.c.id).where(Factures.__table__.c.vendeur_id==user.id).limit(1)).first():
                    raise ValueError("Cet utilisateur possède un historique de ventes.")
                Affectation.query.filter_by(utilisateur_id=user.id).delete()
                Appareil.query.filter_by(utilisateur_id=user.id).delete()
                _supprimer_photo(user.photo)
                db.session.delete(user)
                db.session.commit()
                flash("Utilisateur supprimé avec succès!", 'success')
            except Exception as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, ValueError) else "Impossible d’enregistrer cette action.", 'danger')

        elif 'modifier_permissions' in request.form:
            try:
                permissions = request.form.getlist('permissions')
                user.permissions = permissions
                db.session.commit()
                flash("Permissions mises à jour avec succès!", 'success')
            except Exception as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, ValueError) else "Impossible d’enregistrer cette action.", 'danger')

        return redirect(url_for('routes.gestion_utilisateurs'))

    utilisateurs = equipe.order_by(User.email).all()
    cible = request.args.get("admin_boutique", type=int) if reseau else None
    if cible is not None and cible not in g.sites:
        abort(404)
    return render_template('gestion_utilisateurs.html', utilisateurs=utilisateurs, all_permissions=all_permissions, cible=cible)

# ==================== ROUTES DE PRODUITS EN ROUTE ====================

@bp.route('/produits_en_route')
@login_required
@permission_required('gestion_produits')
def produits_en_route():
    produits = ProduitsEnRoute.query.all()
    return render_template('produits_en_route.html', produits=produits)

@bp.route('/ajouter_produit_en_route', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_produits')
def ajouter_produit_en_route():
    if request.method == 'GET':
        # L'ajout se fait depuis la modale de la page « produits en route »
        return redirect(url_for('routes.produits_en_route'))
    try:
        produit = Produits.query.get_or_404(int(request.form['produit_id']))
        quantite = int(request.form['quantite'])
        prix_achat = request.form.get('prix_achat')
        prix_achat = montant_decimal(prix_achat) if prix_achat not in (None, '') else None
        if quantite <= 0:
            raise ValueError("La quantité doit être supérieure à 0.")

        db.session.add(ProduitsEnRoute(
            produit_id=produit.id,
            quantite=quantite,
            prix_achat=prix_achat
        ))
        produit.en_route = (produit.en_route or 0) + quantite
        db.session.commit()
        flash('Produit en route ajouté !', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de l'ajout du produit en route : {e}", 'danger')
    return redirect(url_for('routes.produits_en_route'))

@bp.route('/receptionner_produit_en_route/<int:id>', methods=['POST'])
@login_required
@permission_required('gestion_produits')
def receptionner_produit_en_route(id):
    produit_en_route = ProduitsEnRoute.query.filter_by(id=id).with_for_update().first_or_404()
    produit = Produits.query.filter_by(id=produit_en_route.produit_id).with_for_update().first_or_404()
    destination = request.form.get('destination', 'magasin')

    if produit_en_route.statut == 'arrivé':
        flash("Ce produit a déjà été réceptionné.", 'warning')
        return redirect(url_for('routes.produits_en_route'))

    try:
        produit_en_route.statut = 'arrivé'
        produit.en_route = max(0, (produit.en_route or 0) - produit_en_route.quantite)

        if destination == 'depot':
            produit.quantite_depot = (produit.quantite_depot or 0) + produit_en_route.quantite
            db.session.add(TransactionDepot(
                produit_id=produit.id,
                quantite=produit_en_route.quantite,
                type_transaction='entree',
                description='Arrivée produit en route'
            ))
        else:
            produit.quantite += produit_en_route.quantite
            db.session.add(TransactionsProduit(
                produit_id=produit.id,
                type='entree',
                quantite=produit_en_route.quantite,
                description='Arrivée produit en route'
            ))

        db.session.commit()
        flash('Produit réceptionné et transféré avec succès !', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la réception : {e}", "danger")
    return redirect(url_for('routes.produits_en_route'))

@bp.route('/modifier_produit_en_route/<int:id>', methods=['GET', 'POST'])
@login_required
@permission_required('gestion_produits')
def modifier_produit_en_route(id):
    if request.method == 'GET':
        return redirect(url_for('routes.produits_en_route'))
    produit_en_route = ProduitsEnRoute.query.get_or_404(id)
    if produit_en_route.statut == 'arrivé':
        flash("Un produit déjà réceptionné ne peut plus être modifié.", 'warning')
        return redirect(url_for('routes.produits_en_route'))
    try:
        nouvelle_quantite = int(request.form['quantite'])
        if nouvelle_quantite <= 0:
            raise ValueError("La quantité doit être supérieure à 0.")
        nouveau_produit = Produits.query.get_or_404(int(request.form.get('produit_id', produit_en_route.produit_id)))
        ancien_produit = Produits.query.get_or_404(produit_en_route.produit_id)

        # Mettre à jour le compteur « en route » des produits concernés
        ancien_produit.en_route = max(0, (ancien_produit.en_route or 0) - produit_en_route.quantite)
        nouveau_produit.en_route = (nouveau_produit.en_route or 0) + nouvelle_quantite

        prix_achat = request.form.get('prix_achat')
        produit_en_route.produit_id = nouveau_produit.id
        produit_en_route.quantite = nouvelle_quantite
        produit_en_route.prix_achat = montant_decimal(prix_achat) if prix_achat not in (None, '') else None
        db.session.commit()

        # Passer au statut « arrivé » doit passer par la réception (qui met le stock à jour)
        if request.form.get('statut') == 'arrivé':
            flash("Produit modifié. Utilisez le bouton « Réceptionner » pour l'enregistrer comme arrivé et mettre le stock à jour.", 'info')
        else:
            flash('Produit en route modifié !', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Erreur lors de la modification : {e}", 'danger')
    return redirect(url_for('routes.produits_en_route'))

# ==================== ROUTES DE GESTION DES LIVRAISONS ====================
STATUTS_DEPOT = {"en_attente": "En attente", "en_preparation": "En préparation",
                 "partielle": "Livraison partielle", "livree": "Livrée", "annulee": "Annulée"}


def _cumuls_depot(livraison_id):
    return dict(db.session.query(LigneBonDepot.vente_id, func.sum(LigneBonDepot.quantite))
                .join(BonDepot, BonDepot.id == LigneBonDepot.bon_id)
                .filter(BonDepot.livraison_id == livraison_id)
                .group_by(LigneBonDepot.vente_id).all())


def _reste_depot():
    return db.session.query(func.sum(stocks.quantite_restante())).filter(
        Ventes.facture_id == Factures.id, stocks.ligne_depot()).correlate(Factures, LivraisonDepot).scalar_subquery()


@bp.route("/depot/bons/<int:id>")
@login_required
@permission_required("gestion_depot")
def bon_depot(id):
    bon = BonDepot.query.options(joinedload(BonDepot.lignes),
        joinedload(BonDepot.livraison).joinedload(LivraisonDepot.facture)).filter_by(id=id).first_or_404()
    return render_template("bon_depot.html", bon=bon, livraison=bon.livraison,
                           facture=bon.livraison.facture)


@bp.route('/gestion_livraisons')
@login_required
@permission_required('gestion_depot')
def gestion_livraisons():
    statut = request.args.get("statut", "en_attente")
    if statut not in (*STATUTS_DEPOT, "tous"):
        statut = "en_attente"
    client = request.args.get("client", "").strip()
    query = LivraisonDepot.query.join(LivraisonDepot.facture)
    if client:
        numero = client.lstrip("#")
        filtre = Factures.nom_client.icontains(client, autoescape=True)
        if numero.isdecimal() and len(numero) <= 9:
            filtre = or_(filtre, Factures.id == int(numero))
        query = query.filter(filtre)
    query = listes.dates(query, LivraisonDepot.date_commande, "start_date", "end_date")
    stats = dict(query.with_entities(LivraisonDepot.statut, func.count()).group_by(
        LivraisonDepot.statut).all())
    stats["tous"] = sum(stats.values())
    if statut != "tous":
        query = query.filter(LivraisonDepot.statut == statut)
    nav = listes.pagination(stats.get(statut, 0))
    tris = {"date": LivraisonDepot.date_commande.desc(), "ancien": LivraisonDepot.date_commande,
            "client": Factures.nom_client, "id": Factures.id.desc(), "total": Factures.montant_total.desc()}
    tri = request.args.get("sort", "date")
    if tri not in tris:
        tri = "date"
    articles = db.session.query(func.sum(Ventes.quantite)).filter(
        Ventes.facture_id == Factures.id, stocks.ligne_depot()).correlate(Factures).scalar_subquery()
    lignes = query.options(contains_eager(LivraisonDepot.facture)).add_columns(
        articles, _reste_depot()).order_by(tris[tri], LivraisonDepot.id.desc())
    return render_template("gestion_livraisons.html", lignes=listes.portion(lignes, nav),
                           nav=nav, stats=stats, statuts=STATUTS_DEPOT, statut=statut,
                           tri=tri, client=client)


@bp.route('/livraison/<int:id>/details-ajax')
@login_required
@permission_required('gestion_depot')
def livraison_details_ajax(id):
    livraison = LivraisonDepot.query.options(joinedload(LivraisonDepot.facture),
        joinedload(LivraisonDepot.prepareur)).filter_by(id=id).first_or_404()
    ventes = Ventes.query.options(joinedload(Ventes.produit)).filter_by(
        facture_id=livraison.facture_id).filter(
            Ventes.retrait_depot.is_(True) if livraison.facture.type_livraison == "mixte" else True).all()
    bons = BonDepot.query.filter_by(livraison_id=id).order_by(BonDepot.numero.desc()).all()
    remises = _cumuls_depot(id) if bons else {}
    if livraison.statut == 'livree' and not bons:
        remises = {v.id:v.quantite for v in ventes}
    return render_template('partials/livraison_details_modal.html', livraison=livraison,
                           bons=bons, remises=remises,
                           facture=livraison.facture, ventes=ventes, statuts=STATUTS_DEPOT)


@bp.route('/api/livraisons/statut/<int:id>', methods=['PUT'])
@login_required
@permission_required('gestion_depot')
def update_statut_livraison(id):
    """API pour mettre à jour le statut d'une livraison"""
    
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(success=False, message="Requête invalide."), 400
    # Même ordre de verrouillage que la modification et l'annulation de facture.
    facture = Factures.query.join(LivraisonDepot, LivraisonDepot.facture_id == Factures.id).filter(
        LivraisonDepot.id == id).with_for_update(of=Factures).first_or_404()
    livraison = LivraisonDepot.query.filter_by(id=id).with_for_update().first_or_404()
    ancien = livraison.statut
    statut = data.get("statut")
    notes = data.get("notes", livraison.notes)
    if notes is not None and not isinstance(notes, str):
        return jsonify(success=False, message="Notes invalides."), 400
    if data.get("statut_attendu", ancien) != ancien:
        return jsonify(success=False, message="Commande modifiée. Actualisez la liste."), 409
    if facture.annulee or facture.type_livraison not in ("depot", "mixte"):
        return jsonify(success=False, message="Facture indisponible pour le dépôt."), 409
    if ancien == "livree" or (ancien == "partielle" and statut != "livree"):
        return jsonify(success=False, message="Retrait déjà enregistré. Vérifiez les bons."), 409
    if statut not in ("en_attente", "en_preparation", "livree", "annulee") or statut == ancien:
        return jsonify(success=False, message="Changement de statut invalide."), 400
    if (statut == "en_preparation" and ancien != "en_attente") or (
            ancien == "annulee" and statut != "en_attente"):
        return jsonify(success=False, message="Actualisez les commandes."), 409

    try:
        bon = None
        if statut != "annulee":
            ventes = Ventes.query.options(joinedload(Ventes.produit)).filter_by(
                facture_id=facture.id).filter(
                    Ventes.retrait_depot.is_(True) if facture.type_livraison == "mixte" else True
                ).order_by(Ventes.id).all()
            if not ventes:
                raise ValueError("Aucun article à livrer.")
            remises = _cumuls_depot(id) if ancien == "partielle" else {}
            reste = {v.id: v.quantite - remises.get(v.id, 0) for v in ventes}
            stocks.verifier_depot(((v.produit_id, reste[v.id]) for v in ventes), facture.id)
        if statut == "en_preparation":
            livraison.date_preparation = datetime.utcnow()
            livraison.prepareur_id = current_user.id
        elif statut == "livree":
            numero = BonDepot.query.filter_by(livraison_id=id).count() + 1
            if data.get("numero", 1) != numero:
                return jsonify(success=False, message="Un autre retrait a été enregistré. Actualisez la liste."), 409
            # Un ancien client peut encore remettre une commande entière au premier passage.
            saisie = data.get("quantites", {str(k):v for k,v in reste.items()} if numero == 1 else None)
            if not isinstance(saisie, dict) or set(saisie) != {str(k) for k in reste}:
                raise ValueError("Vérifiez les lignes de la commande.")
            for cle, q in saisie.items():
                if type(q) is not int or not 0 <= q <= reste[int(cle)]:
                    raise ValueError("Quantité invalide ou supérieure au solde.")
            total = sum(saisie.values())
            if not total:
                raise ValueError("Indiquez au moins une unité à remettre.")
            solde = sum(reste.values()) - total
            frais = montant_decimal(data.get("frais_livraison", 0))
            livraison.frais_livraison = montant_decimal((livraison.frais_livraison or 0) + frais)
            bon = BonDepot(livraison_id=id, numero=numero, operateur=current_user.firstname or current_user.email,
                           notes=notes, frais=frais)
            db.session.add(bon)
            db.session.flush()  # Un seul bon possible par commande et par numéro de retrait.
            for v in ventes:
                q = saisie[str(v.id)]
                bon.lignes.append(LigneBonDepot(vente_id=v.id, article=v.produit.nom,
                    commande=v.quantite, avant=remises.get(v.id, 0), quantite=q))
                if not q:
                    continue
                if not Produits.query.filter(Produits.id == v.produit_id, Produits.quantite_depot >= q).update(
                        {Produits.quantite_depot: Produits.quantite_depot - q}, synchronize_session=False):
                    raise ValueError("Stock dépôt insuffisant.")
                db.session.add(TransactionDepot(produit_id=v.produit_id, type_transaction="sortie",
                    quantite=q, description=f"{bon.reference} · Facture #{facture.id}"))
            if solde:
                statut = "partielle"
            else:
                livraison.date_livree = datetime.utcnow()

        livraison.statut = statut
        livraison.notes = notes
        resultat = dict(success=True, statut=statut, message=STATUTS_DEPOT[statut])
        if bon:
            resultat.update(bon=url_for("routes.bon_depot", id=bon.id), reference=bon.reference,
                            remis=total, reste=solde)
        db.session.commit()
        return jsonify(resultat)
    except ValueError as erreur:
        db.session.rollback()
        return jsonify(success=False, message=str(erreur)), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify(success=False, message="Conflit de validation. Vérifiez les bons avant de réessayer."), 409


@bp.route('/livraisons_client')
@login_required
@permission_required('gestion_ventes')
def livraisons_client():
    """Page pour voir l'état des livraisons (pour les vendeurs/clients)"""
    
    # Filtrer par nom client si fourni
    nom_client = request.args.get('client', '')
    
    query = LivraisonDepot.query.join(Factures).options(contains_eager(LivraisonDepot.facture)).add_columns(_reste_depot())
    
    if nom_client:
        query = query.filter(Factures.nom_client.ilike(f'%{nom_client}%'))
    
    # Les livraisons non livrées
    livraisons = query.filter(
        LivraisonDepot.statut.in_((*stocks.EN_COURS, 'prete'))
    ).order_by(LivraisonDepot.date_commande.desc()).all()
    
    return render_template('livraisons_client.html',
                         livraisons=livraisons,
                         nom_client=nom_client)

# ==================== ROUTE DE SAUVEGARDE ====================

@bp.route('/telecharger_base_donnees')
@login_required
@permission_required('gestion_utilisateurs')
def telecharger_base_donnees():
    if not current_user.is_admin():
        return "Accès réservé à l’administration du réseau.", 403
    try:
        db_uri = current_app.config.get('SQLALCHEMY_DATABASE_URI')
        base_locale = db_uri.startswith('sqlite:///')
        db_file = db_uri.replace('sqlite:///', '') if base_locale else None
        if base_locale and not os.path.exists(db_file):
            flash("Fichier de base de données introuvable!", "danger")
            return redirect(url_for('routes.gestion_utilisateurs'))

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        sqlite_filename = f"backup_{timestamp}.db"
        sql_filename = f"backup_{timestamp}.sql"
        zip_filename = f"backup_base_donnees_{timestamp}.zip"

        with tempfile.TemporaryDirectory() as temp_dir:
            sqlite_path = os.path.join(temp_dir, sqlite_filename)
            if base_locale:
                # API de sauvegarde SQLite : copie cohérente même si l'application écrit en même temps
                source = sqlite3.connect(db_file)
                destination = sqlite3.connect(sqlite_path)
                try:
                    source.backup(destination)
                finally:
                    destination.close()
                    source.close()
            else:
                # Base distante (PostgreSQL) : on la recopie dans un fichier SQLite,
                # le même format que les sauvegardes habituelles
                from .transfert import creer_moteur, copier
                moteur_fichier = creer_moteur(f"sqlite:///{sqlite_path}")
                try:
                    copier(db.engine, moteur_fichier, journal=lambda *_: None)
                finally:
                    moteur_fichier.dispose()
            destination = sqlite3.connect(sqlite_path)
            try:
                sql_dump = "\n".join(destination.iterdump())
            finally:
                destination.close()

            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zipf:
                zipf.write(sqlite_path, arcname=sqlite_filename)
                zipf.writestr(sql_filename, sql_dump)
                zipf.writestr('README.txt', f"Sauvegarde créée le {datetime.now()}")
        zip_buffer.seek(0)

        return send_file(
            zip_buffer,
            as_attachment=True,
            download_name=zip_filename,
            mimetype='application/zip'
        )

    except Exception as e:
        logger.exception("Erreur lors de la sauvegarde de la base")
        flash(f"Erreur lors du téléchargement: {str(e)}", "danger")
        return redirect(url_for('routes.gestion_utilisateurs'))

# ==================== FONCTIONS UTILITAIRES ====================

def generate_unique_filename(filename):
    secure_name = secure_filename(filename)
    unique_id = uuid.uuid4().hex
    return f"{unique_id}_{secure_name}"

def compress_image(file_path, quality=85):
    try:
        img = Image.open(file_path)
        img.save(file_path, quality=quality)
    except Exception as e:
        print(f"Erreur lors de la compression de l'image : {e}")

ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def delete_file(file_path):
    if os.path.exists(file_path):
        os.remove(file_path)

# ==================== LOADER FLASK-LOGIN ====================

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))