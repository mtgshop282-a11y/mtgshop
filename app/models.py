from . import db,bcrypt
from datetime import datetime
from decimal import Decimal
from flask_login import UserMixin
from sqlalchemy import JSON
from uuid import uuid4


def cle_unique():
    return uuid4().hex


class Boutique(db.Model):
    __tablename__ = 'boutiques'
    adresse = db.Column(db.String(160))
    numero_impot = db.Column(db.String(64))
    telephone = db.Column(db.String(64))
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False, unique=True)
    cle = db.Column(db.String(32), default=cle_unique, nullable=False, unique=True)


class RecuVente(db.Model):
    """Même transaction que la vente. Clé privée au compte et au site."""
    __tablename__ = "recus_ventes"
    boutique_id = db.Column(db.Integer, primary_key=True)
    vendeur_id = db.Column(db.Integer, primary_key=True)
    cle = db.Column(db.String(36), primary_key=True)
    empreinte = db.Column(db.String(64), nullable=False)
    ticket = db.Column(db.Text, nullable=False)


class Locale:
    """Données dont les lectures et écritures appartiennent à un seul site."""
    boutique_id = db.Column(db.Integer, db.ForeignKey('boutiques.id'), nullable=False,
                           index=True, default=1, server_default='1')


class User(UserMixin, db.Model):
    __tablename__ = 'user'
    boutique_id = db.Column(db.Integer, db.ForeignKey('boutiques.id'), nullable=False, default=1, server_default='1')
    identite = db.Column(db.String(32), nullable=False, default=cle_unique, unique=True)
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(100), unique=True, nullable=False)
    password = db.Column(db.String(100), nullable=False)
    firstname = db.Column(db.String(100), nullable=True)
    lastname = db.Column(db.String(100), nullable=True)
    photo = db.Column(db.String(200), nullable=True)
    role = db.Column(db.String(50), default='vendeur')
    permissions = db.Column(JSON, nullable=True)

    def set_password(self, password):
        self.password = bcrypt.generate_password_hash(password).decode('utf-8')

    def check_password(self, password):
        return bcrypt.check_password_hash(self.password, password)

    def is_admin(self):
        return self.role == 'admin'

    def is_admin_boutique(self):
        return self.role == 'admin_boutique'

    def gere_equipe(self):
        return self.is_admin() or self.is_admin_boutique()

    @property
    def libelle_role(self):
        return {'admin': 'Administrateur réseau', 'admin_boutique': 'Administrateur de boutique'}.get(self.role, self.role)

    # Anciennes orthographes encore présentes dans les permissions enregistrées en base
    PERMISSION_ALIASES = {
        'gestion_depenses_recurrentes': {'gestion_depenses_recurentes'},
    }

    def has_permission(self, permission):
        if self.is_admin():
            return True
        if self.is_admin_boutique():
            from .reseau import DROITS
            return permission == 'gestion_utilisateurs' or permission in DROITS
        droits = getattr(self, '_droits_locaux', self.permissions) or []
        if permission in droits:
            return True
        return any(alias in droits for alias in self.PERMISSION_ALIASES.get(permission, ()))

class Produits(Locale, db.Model):
    __tablename__ = 'produits'
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(200))
    prix = db.Column(db.Numeric(16, 2), nullable=False)
    prix_achat = db.Column(db.Numeric(16, 2), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    quantite_depot = db.Column(db.Integer, default=0)
    photo = db.Column(db.String(200))
    code_barres = db.Column(db.String(64))
    reference = db.Column(db.String(32), nullable=False, default=cle_unique)
    __table_args__ = (db.Index('uq_site_code', 'boutique_id', 'code_barres', unique=True),
                      db.Index('uq_site_reference', 'boutique_id', 'reference', unique=True))
    seuil = db.Column(db.Integer, nullable=False, default=5, server_default='5')
    en_route = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f"<Produit {self.nom}>"

class TransactionsProduit(Locale, db.Model):
    __table_args__ = (db.Index('ix_site_mouvement_date', 'boutique_id', 'date_transaction'),)
    __tablename__ = 'transactions_produit'
    operateur = db.Column(db.String(100))
    id = db.Column(db.Integer, primary_key=True)
    produit_id = db.Column(db.Integer, db.ForeignKey('produits.id'), nullable=False)
    type = db.Column(db.Enum('entree', 'sortie', name='type_mouvement'), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    date_transaction = db.Column(db.DateTime, default=datetime.utcnow)
    description = db.Column(db.Text, nullable=True)

    produit = db.relationship('Produits', backref='transactions')

    def __repr__(self):
        return f"<Transaction {self.type} pour le produit {self.produit_id}>"

class Clients(Locale, db.Model):
    __tablename__ = 'clients'
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False)
    __table_args__ = (db.Index('uq_site_client', 'boutique_id', 'nom', unique=True),)
    telephone = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(100), nullable=True)
    adresse = db.Column(db.String(200), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    date_creation = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<Client {self.nom}>"

class Factures(Locale, db.Model):
    __table_args__ = (db.Index('ix_site_facture_date', 'boutique_id', 'date_facture'),)
    __tablename__ = 'factures'
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('clients.id'), nullable=True)
    nom_client = db.Column(db.String(100), nullable=False)
    montant_total = db.Column(db.Numeric(16, 2), nullable=False)
    date_facture = db.Column(db.DateTime, default=datetime.utcnow)
    paiement_credit = db.Column(db.Boolean, default=False)
    montant_cash = db.Column(db.Numeric(16, 2), default=0)
    montant_credit = db.Column(db.Numeric(16, 2), default=0)
    a_ete_en_credit = db.Column(db.Boolean, default=False)
    type_livraison = db.Column(db.String(20), default='sur_place')
    lieu_retrait = db.Column(db.String(50), nullable=True)
    annulee = db.Column(db.Boolean, default=False)
    date_annulation = db.Column(db.DateTime, nullable=True)
    # Utilisateur qui a enregistré la vente (vide pour les factures antérieures)
    vendeur_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)

    client = db.relationship('Clients', backref='factures', lazy=True)
    vendeur = db.relationship('User', foreign_keys=[vendeur_id])
    ventes = db.relationship('Ventes', backref='facture', lazy=True)

    def __repr__(self):
        return f"<Facture {self.id} pour {self.nom_client}>"

class Paiements(Locale, db.Model):
    __tablename__ = 'paiements'
    id = db.Column(db.Integer, primary_key=True)
    facture_id = db.Column(db.Integer, db.ForeignKey('factures.id'), nullable=False)
    montant = db.Column(db.Numeric(16, 2), nullable=False)
    date_paiement = db.Column(db.DateTime, nullable=False, default=datetime.now)
    description = db.Column(db.String(200))
    mode_paiement = db.Column(db.String(50), default='cash')
    
    facture = db.relationship('Factures', backref=db.backref('paiements', lazy=True))

class Ventes(Locale, db.Model):
    __table_args__ = (db.Index('ix_site_vente_facture', 'boutique_id', 'facture_id'),)
    __tablename__ = 'ventes'
    id = db.Column(db.Integer, primary_key=True)
    produit_id = db.Column(db.Integer, db.ForeignKey('produits.id'), nullable=False)
    facture_id = db.Column(db.Integer, db.ForeignKey('factures.id'), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    montant_total = db.Column(db.Numeric(16, 2), nullable=False)
    # Prix figés au moment de la vente : le bénéfice et la remise ne bougent plus
    # si le catalogue change ensuite (vides pour les ventes antérieures).
    prix_achat_unitaire = db.Column(db.Numeric(16, 2), nullable=True)
    # Les anciennes factures utilisent leur mode global.
    retrait_depot = db.Column(db.Boolean, nullable=True)
    prix_catalogue_unitaire = db.Column(db.Numeric(16, 2), nullable=True)

    produit = db.relationship('Produits', backref='ventes')

    @property
    def prix_unitaire(self):
        return self.montant_total / self.quantite if self.quantite else 0

    @property
    def remise(self):
        """Remise totale accordée sur la ligne (0 si vendue au prix catalogue ou au-dessus)."""
        if self.prix_catalogue_unitaire is None:
            return Decimal('0.00')
        return max(Decimal('0.00'), self.prix_catalogue_unitaire * self.quantite - self.montant_total)
    benefice = db.relationship('Benefices', backref='vente', uselist=False)

    def __repr__(self):
        return f"<Vente {self.id} pour le produit {self.produit_id}>"

class Benefices(Locale, db.Model):
    __tablename__ = 'benefices'
    id = db.Column(db.Integer, primary_key=True)
    vente_id = db.Column(db.Integer, db.ForeignKey('ventes.id'), nullable=False)
    montant_benefice = db.Column(db.Numeric(16, 2), nullable=False)

    def __repr__(self):
        return f"<Bénéfice {self.id} pour la vente {self.vente_id}>"

class Panier(Locale, db.Model):
    __tablename__ = 'panier'
    id = db.Column(db.Integer, primary_key=True)
    produit_id = db.Column(db.Integer, db.ForeignKey('produits.id'), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    prix = db.Column(db.Numeric(16, 2), nullable=False)
    session_id = db.Column(db.String(100), nullable=False)

    produit = db.relationship('Produits', backref='panier')

class Depenses(Locale, db.Model):
    __tablename__ = 'depenses'
    compte = db.Column(db.String(10))
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(200), nullable=False)
    montant = db.Column(db.Numeric(16, 2), nullable=False)
    date_depense = db.Column(db.DateTime, default=datetime.utcnow)
    categorie = db.Column(db.String(100), nullable=True)
    est_recurrente = db.Column(db.Boolean, default=False)
    frequence_recurrence = db.Column(db.String(50), nullable=True)

    def __repr__(self):
        return f"<Dépense {self.description} - {self.montant}>"

class TransactionDepot(Locale, db.Model):
    __tablename__ = 'transaction_depot'
    operateur = db.Column(db.String(100))
    id = db.Column(db.Integer, primary_key=True)
    produit_id = db.Column(db.Integer, db.ForeignKey('produits.id'), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    type_transaction = db.Column(db.String(10), nullable=False)
    date_transaction = db.Column(db.DateTime, default=datetime.utcnow)
    description = db.Column(db.Text, nullable=True)

    produit = db.relationship('Produits', backref='transactions_depot')

    def __repr__(self):
        return f"<TransactionDepot {self.id} - Produit {self.produit_id}>"

class Caisse(Locale, db.Model):
    __tablename__ = 'caisse'
    vendeur_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    operateur = db.Column(db.String(100))
    reference = db.Column(db.String(32))
    __table_args__ = (db.Index("ix_journal_caisse", "boutique_id", "vendeur_id", "date_transaction", "id"),
                      db.Index("ix_facture_caisse", "boutique_id", "facture_id"))
    id = db.Column(db.Integer, primary_key=True)
    type_transaction = db.Column(db.String(10), nullable=False)
    montant = db.Column(db.Numeric(16, 2), nullable=False)
    description = db.Column(db.String(200))
    date_transaction = db.Column(db.DateTime, nullable=False, default=datetime.now)
    # Renseigné pour les écritures automatiques liées à une facture
    facture_id = db.Column(db.Integer, db.ForeignKey('factures.id'), nullable=True)

    def __repr__(self):
        return f"<Caisse {self.id} - {self.type_transaction} {self.montant}>"

class CompteBancaire(Locale, db.Model):
    __tablename__ = 'compte_bancaire'
    operateur = db.Column(db.String(100))
    reference = db.Column(db.String(32))
    __table_args__ = (db.Index("ix_journal_compte_bancaire", "boutique_id", "date_transaction", "id"),
                      db.Index("ix_facture_compte_bancaire", "boutique_id", "facture_id"))
    id = db.Column(db.Integer, primary_key=True)
    type_transaction = db.Column(db.String(10), nullable=False)
    montant = db.Column(db.Numeric(16, 2), nullable=False)
    description = db.Column(db.String(200))
    date_transaction = db.Column(db.DateTime, nullable=False, default=datetime.now)
    facture_id = db.Column(db.Integer, db.ForeignKey('factures.id'), nullable=True)

    def __repr__(self):
        return f"<CompteBancaire {self.id} - {self.type_transaction} {self.montant}>"

class ProduitsEnRoute(Locale, db.Model):
    __tablename__ = 'produits_en_route'
    id = db.Column(db.Integer, primary_key=True)
    produit_id = db.Column(db.Integer, db.ForeignKey('produits.id'), nullable=False)
    quantite = db.Column(db.Integer, nullable=False)
    prix_achat = db.Column(db.Numeric(16, 2), nullable=True)
    date_commande = db.Column(db.DateTime, default=datetime.utcnow)
    statut = db.Column(db.String(50), default='en attente')

    produit = db.relationship('Produits', backref='produits_en_route')

    def __repr__(self):
        return f"<ProduitEnRoute {self.id} - Produit {self.produit_id} - Qte {self.quantite}>"

class LivraisonDepot(Locale, db.Model):
    __table_args__ = (db.Index('ix_site_livraison_statut', 'boutique_id', 'statut'),)
    __tablename__ = 'livraison_depot'
    
    id = db.Column(db.Integer, primary_key=True)
    facture_id = db.Column(db.Integer, db.ForeignKey('factures.id'), nullable=False)
    statut = db.Column(db.String(20), default='en_attente')
    lieu_retrait = db.Column(db.String(50), default='depot_principal')
    date_commande = db.Column(db.DateTime, default=datetime.utcnow)
    date_preparation = db.Column(db.DateTime, nullable=True)
    date_livree = db.Column(db.DateTime, nullable=True)
    vendeur_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    prepareur_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    frais_livraison = db.Column(db.Numeric(16, 2), default=0)
    
    facture = db.relationship('Factures', backref='livraison_depot')
    vendeur = db.relationship('User', foreign_keys=[vendeur_id])
    prepareur = db.relationship('User', foreign_keys=[prepareur_id])

    def __repr__(self):
        return f"<LivraisonDepot {self.id} - Facture {self.facture_id}>"


class BonDepot(Locale, db.Model):
    __tablename__ = "bons_depot"
    __table_args__ = (db.UniqueConstraint("livraison_id", "numero"),)
    id = db.Column(db.Integer, primary_key=True)
    livraison_id = db.Column(db.Integer, db.ForeignKey("livraison_depot.id"), nullable=False)
    numero = db.Column(db.Integer, nullable=False)
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    operateur = db.Column(db.String(255), nullable=False)
    frais = db.Column(db.Numeric(16, 2), nullable=False)
    notes = db.Column(db.Text)
    livraison = db.relationship("LivraisonDepot")
    lignes = db.relationship("LigneBonDepot", order_by="LigneBonDepot.id")

    @property
    def reference(self):
        return f"BL-{self.livraison_id:05d}-{self.numero:02d}"


class LigneBonDepot(Locale, db.Model):
    """Copie au moment du retrait, conservée même après une annulation de facture."""
    __tablename__ = "lignes_bon_depot"
    id = db.Column(db.Integer, primary_key=True)
    bon_id = db.Column(db.Integer, db.ForeignKey("bons_depot.id"), nullable=False, index=True)
    vente_id = db.Column(db.Integer, nullable=False, index=True)
    article = db.Column(db.Text, nullable=False)
    commande = db.Column(db.Integer, nullable=False)
    avant = db.Column(db.Integer, nullable=False)
    quantite = db.Column(db.Integer, nullable=False)

    @property
    def reste(self):
        return self.commande - self.avant - self.quantite


class ClotureCaisse(Locale, db.Model):
    __tablename__ = 'clotures_caisse'
    vendeur_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.DateTime, default=datetime.now, nullable=False)
    derniere_ecriture = db.Column(db.Integer, nullable=False)
    __table_args__ = (db.Index('uq_site_cloture', 'boutique_id', 'derniere_ecriture', unique=True),)
    attendu = db.Column(db.Numeric(16, 2), nullable=False)
    compte = db.Column(db.Numeric(16, 2), nullable=False)
    motif = db.Column(db.String(200), nullable=False)
    operateur = db.Column(db.String(100), nullable=False)


class Affectation(db.Model):
    __tablename__ = 'affectations'
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    boutique_id = db.Column(db.Integer, db.ForeignKey('boutiques.id'), primary_key=True)
    droits = db.Column(JSON, nullable=False)


class Appareil(db.Model):
    __tablename__ = 'appareils'
    id = db.Column(db.String(32), primary_key=True, default=cle_unique)
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    nom = db.Column(db.String(200), nullable=False)
    connexion = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    revoque = db.Column(db.Boolean, nullable=False, default=False)


class Evenement(db.Model):
    __tablename__ = 'journal_reseau'
    id = db.Column(db.Integer, primary_key=True)
    boutique_id = db.Column(db.Integer, db.ForeignKey('boutiques.id'), nullable=False)
    date = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    auteur = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(250), nullable=False)
    appareil = db.Column(db.String(32))


class Operation(db.Model):
    __tablename__ = 'operations_locales'
    id = db.Column(db.String(36), primary_key=True)
    boutique_id = db.Column(db.Integer, db.ForeignKey('boutiques.id'), nullable=False)
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    empreinte = db.Column(db.String(64), nullable=False)
    nature = db.Column(db.String(20), nullable=False)
    saisie = db.Column(db.DateTime, nullable=False)
    synchro = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    numero = db.Column(db.Integer, nullable=False)
