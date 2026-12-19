from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_bcrypt import Bcrypt
import os
import secrets
import logging

db = SQLAlchemy()
login_manager = LoginManager()
bcrypt = Bcrypt()

# Configuration du logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def _charger_cle_secrete(db_dir):
    """Retourne la clé secrète : variable d'environnement SECRET_KEY, sinon une clé
    générée une seule fois et conservée dans db/.secret_key (les sessions survivent
    ainsi aux redémarrages sans que la clé soit écrite en dur dans le code)."""
    cle = os.environ.get('SECRET_KEY')
    if cle:
        return cle
    chemin = os.path.join(db_dir, '.secret_key')
    try:
        if os.path.exists(chemin):
            with open(chemin, 'r', encoding='utf-8') as f:
                cle = f.read().strip()
        if not cle:
            cle = secrets.token_hex(32)
            with open(chemin, 'w', encoding='utf-8') as f:
                f.write(cle)
    except OSError:
        logger.warning("Impossible de lire/écrire db/.secret_key : clé temporaire utilisée.")
        cle = secrets.token_hex(32)
    return cle


def _database_uri(db_dir):
    """DATABASE_URL (ex. PostgreSQL en production) ou SQLite local par défaut."""
    url = os.environ.get('DATABASE_URL')
    if url:
        # Render/Heroku fournissent parfois "postgres://", refusé par SQLAlchemy 2
        if url.startswith('postgres://'):
            url = 'postgresql://' + url[len('postgres://'):]
        return url
    return f"sqlite:///{os.path.join(db_dir, 'gestion_stock.sqlite')}"


# Colonnes ajoutées après la création de la base : (table, colonne, type SQL)
COLONNES_TRESORERIE = [
    ("caisse", "vendeur_id", 'INTEGER REFERENCES "user"(id)'),
    ("clotures_caisse", "vendeur_id", 'INTEGER REFERENCES "user"(id)'),
    ("caisse", "operateur", "VARCHAR(100)"),
    ("compte_bancaire", "operateur", "VARCHAR(100)"),
    ("caisse", "reference", "VARCHAR(32)"),
    ("compte_bancaire", "reference", "VARCHAR(32)"),
]


COLONNES_AJOUTEES = COLONNES_TRESORERIE + [
    ('boutiques', 'adresse', 'VARCHAR(160)'),
    ('boutiques', 'numero_impot', 'VARCHAR(64)'),
    ('boutiques', 'telephone', 'VARCHAR(64)'),
    ('depenses', 'compte', 'VARCHAR(10)'),
    ('produits', 'code_barres', 'VARCHAR(64)'),
    ('produits', 'seuil', 'INTEGER NOT NULL DEFAULT 5'),
    ('transaction_depot', 'operateur', 'VARCHAR(100)'),
    ('transactions_produit', 'operateur', 'VARCHAR(100)'),
    ('produits', 'photo', 'VARCHAR(200)'),
    ('factures', 'vendeur_id', 'INTEGER'),
    ('ventes', 'retrait_depot', 'BOOLEAN'),
    ('ventes', 'prix_achat_unitaire', 'NUMERIC(16,2)'),
    ('ventes', 'prix_catalogue_unitaire', 'NUMERIC(16,2)'),
    ('caisse', 'facture_id', 'INTEGER'),
    ('compte_bancaire', 'facture_id', 'INTEGER'),
]


def _migrer_schema():
    """Ajoute les colonnes manquantes aux tables existantes (idempotent).
    Les anciennes lignes gardent ces colonnes vides."""
    from sqlalchemy import inspect, text
    inspecteur = inspect(db.engine)
    tables = set(inspecteur.get_table_names())
    with db.engine.begin() as conn:
        for table, colonne, type_sql in COLONNES_AJOUTEES:
            if table not in tables:
                continue  # table créée plus tard par db.create_all(), déjà complète
            existantes = {c['name'] for c in inspecteur.get_columns(table)}
            if colonne not in existantes:
                conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {colonne} {type_sql}'))
                logger.info(f"Migration : colonne {table}.{colonne} ajoutée")


def create_app(*, verifier_schema_neon=False):
    production = os.environ.get("RENDER") == "true" or os.environ.get("FLASK_ENV") == "production"
    if production:
        from sqlalchemy.engine import make_url
        if not os.environ.get("SECRET_KEY"):
            raise RuntimeError("SECRET_KEY est requise en production.")
        try:
            url = make_url(os.environ.get("DATABASE_URL", ""))
            valide = url.get_backend_name() in ("postgresql", "postgres") and url.host and url.database
        except Exception:
            valide = False
        if not valide:
            raise RuntimeError("DATABASE_URL PostgreSQL est requise en production.")
        if url.host.endswith(".neon.tech") and url.query.get("sslmode") not in ("require","verify-ca","verify-full"):
            raise RuntimeError("Utilisez la chaîne de connexion sécurisée fournie par Neon.")
    app = Flask(__name__)
    basedir = os.path.abspath(os.path.dirname(__file__))
    db_dir = os.path.join(os.path.dirname(basedir), 'db')
    os.makedirs(db_dir, exist_ok=True)

    app.config['SECRET_KEY'] = _charger_cle_secrete(db_dir)

    # Configuration des dossiers statiques et uploads
    app.config['STATIC_FOLDER'] = os.path.join(basedir, 'static')
    app.config['UPLOAD_FOLDER'] = os.path.join(app.config['STATIC_FOLDER'], 'uploads')
    app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024  # 5 Mo max par requête (photos)
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

    # Base de données
    app.config['SQLALCHEMY_DATABASE_URI'] = _database_uri(db_dir)
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    if not app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite'):
        # Base distante (ex. Neon) : elle ferme les connexions inactives ; on vérifie
        # chaque connexion avant usage et on la renouvelle régulièrement.
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
            'pool_pre_ping': True, 'pool_size': 3, 'max_overflow': 1,
            'pool_timeout': 15, 'pool_use_lifo': True, 'connect_args': {'connect_timeout': 12}
        }

    # Cookies de session plus sûrs
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    if production:
        app.config['SESSION_COOKIE_SECURE'] = True
        app.config['REMEMBER_COOKIE_SECURE'] = True

    db.init_app(app)
    login_manager.init_app(app)
    bcrypt.init_app(app)

    from .routes import bp
    app.register_blueprint(bp)
    from .finance import finance
    app.register_blueprint(finance)

    with app.app_context():
        from .migration_reseau import migrer_reseau
        if verifier_schema_neon:
            # Le lanceur local utilise une base déjà migrée. Une seule lecture
            # évite de refaire les vérifications DDL par table à chaque démarrage.
            from sqlalchemy import text
            if db.engine.dialect.name != "postgresql":
                raise RuntimeError("PostgreSQL requis pour ce lancement.")
            from .models import RecuVente, BonDepot, LigneBonDepot
            colonnes = set(db.session.execute(text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema()"
            )).tuples().all())
            attendues = {(t.name, c.name) for t in db.metadata.tables.values() for c in t.columns}
            ajouts = [m.__table__ for m in (RecuVente, BonDepot, LigneBonDepot)]
            absentes = {t.name for t in ajouts} - {nom for nom, _ in colonnes}
            existantes = {c for c in attendues if c[0] not in absentes}
            ajout_retrait = ("ventes", "retrait_depot") not in colonnes
            ajouts_finance = {(table, champ) for table, champ, _ in COLONNES_TRESORERIE}
            manquantes = ajouts_finance - colonnes
            if not (existantes - ajouts_finance - {("ventes", "retrait_depot")}).issubset(colonnes):
                raise RuntimeError("Schéma PostgreSQL incomplet. Vérifiez les migrations.")
            db.session.remove()
            if absentes or ajout_retrait or manquantes:
                with db.engine.begin() as conn:
                    conn.execute(text("SELECT pg_advisory_xact_lock(715025)"))
                    if manquantes:
                        for table, champ, type_sql in COLONNES_TRESORERIE:
                            if (table, champ) in manquantes:
                                conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{champ}" {type_sql}'))
                        for nom in ("caisse", "compte_bancaire"):
                            for index in db.metadata.tables[nom].indexes:
                                if index.name.startswith(("ix_journal_", "ix_facture_")):
                                    index.create(conn, checkfirst=True)
                    if ajout_retrait:
                        conn.execute(text("ALTER TABLE ventes ADD COLUMN IF NOT EXISTS retrait_depot BOOLEAN"))
                    if absentes:
                        db.metadata.create_all(conn, tables=ajouts, checkfirst=True)
        else:
            _migrer_schema()
            migrer_reseau()

    from .sauvegarde import sauvegarder
    from datetime import date
    from flask import request, abort
    from urllib.parse import urlsplit
    with app.app_context():
        url = db.engine.url
    dernier_jour = None

    @app.before_request
    def proteger_requete():
        nonlocal dernier_jour
        if request.endpoint == "static":
            fichier = request.view_args["filename"].replace(chr(92), "/").lower()
            if fichier.startswith("uploads/temp/") or fichier.endswith((".db", ".sqlite", ".sqlite3", ".sql", ".zip")):
                abort(404)
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            origin = request.headers.get('Origin')
            if request.headers.get('Sec-Fetch-Site') == 'cross-site' or (
                origin and urlsplit(origin).netloc != request.host
            ):
                abort(403)
        if (request.endpoint in ('static', 'routes.sante') or app.testing
                or url.get_backend_name() != 'sqlite' or not url.database
                or url.database == ':memory:' or dernier_jour == date.today()):
            return
        try:
            sauvegarder(url.database)
            dernier_jour = date.today()
        except Exception:
            logger.exception("Sauvegarde quotidienne impossible")

    @app.before_request
    def serialiser_ecritures():
        # SQLite ignore FOR UPDATE. Réserver l’écriture avant la lecture du solde.
        if (url.get_backend_name() == "sqlite" and request.method in ("POST", "PUT", "DELETE")
                and request.endpoint in {"reseau.transferer", "reseau.creer",
                                         "finance.cloturer", "finance.virer",
                                         "routes.modifier_depense", "routes.modifier_depense_recurrente",
                                         "routes.supprimer_depense", "routes.supprimer_depense_recurrente",
                                         "routes.inventaire", "routes.ajouter_transaction_depot",
                                         "routes.receptionner_produit_en_route", "routes.api_ajouter_au_panier",
                                         "routes.paiement_client", "routes.marquer_facture_payee",
                                         "routes.annuler_facture", "routes.modifier_facture",
                                         "routes.update_statut_livraison", "routes.api_finaliser_vente"}):
            db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")

    from .reseau import reseau, choisir_site
    app.register_blueprint(reseau)
    app.before_request(choisir_site)

    @app.after_request
    def reponse_privee(reponse):
        if request.endpoint not in ("static", "routes.service_worker", "routes.sante"):
            reponse.headers["Cache-Control"] = "private, no-store"
        return reponse

    login_manager.login_view = 'routes.login'
    login_manager.login_message = "Veuillez vous connecter pour accéder à cette page."
    login_manager.login_message_category = 'warning'

    return app
