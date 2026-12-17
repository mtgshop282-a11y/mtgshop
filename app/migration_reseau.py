"""Migration atomique du catalogue historique vers la boutique principale."""
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from .models import db, Boutique, Locale, User, Produits, cle_unique


def migrer_reseau():
    with db.engine.begin() as conn:
        sqlite = conn.dialect.name == "sqlite"
        if sqlite:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        elif conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(715025)"))
        db.metadata.create_all(conn)
        if not conn.execute(Boutique.__table__.select().limit(1)).first():
            conn.execute(Boutique.__table__.insert().values(nom="Boutique principale", adresse="Galerie G.T.B Numero 48"))
        op = Operations(MigrationContext.configure(conn))
        for mapping in db.Model.registry.mappers:
            modele = mapping.class_
            if not issubclass(modele, Locale) and modele != User:
                continue
            table = modele.__table__
            nom = table.name
            colonnes = {c['name'] for c in inspect(conn).get_columns(nom)}
            if 'boutique_id' not in colonnes:
                conn.exec_driver_sql(f'ALTER TABLE "{nom}" ADD COLUMN boutique_id INTEGER NOT NULL DEFAULT 1')
                if not sqlite:
                    op.create_foreign_key(f"fk_site_{nom}", nom, "boutiques", ["boutique_id"], ["id"])
            ident = {User: "identite", Produits: "reference"}.get(modele)
            if ident:
                if ident not in colonnes:
                    conn.exec_driver_sql(f'ALTER TABLE "{nom}" ADD COLUMN {ident} VARCHAR(32)')
                ids = conn.execute(text(f'SELECT id FROM "{nom}" WHERE {ident} IS NULL')).scalars().all()
                if ids:
                    conn.execute(text(f'UPDATE "{nom}" SET {ident}=:cle WHERE id=:id'),
                                 [dict(id=i, cle=cle_unique()) for i in ids])
                if not sqlite and ident not in colonnes:
                    op.alter_column(nom, ident, nullable=False)
                if modele == User and ident not in colonnes:
                    op.create_index("uq_user_identite", nom, ["identite"], unique=True)
            if nom in ("clients", "clotures_caisse", "produits"):
                champ = {"clients":"nom", "clotures_caisse":"derniere_ecriture", "produits":"code_barres"}[nom]
                for uq in inspect(conn).get_unique_constraints(nom):
                    if uq['column_names'] == [champ]:
                        # SQLite exige la reconstruction de la table pour une contrainte anonyme.
                        with op.batch_alter_table(nom, naming_convention={"uq":"uq_%(table_name)s_%(column_0_name)s"}) as batch:
                            batch.drop_constraint(uq["name"] or f"uq_{nom}_{champ}", type_="unique")
                for idx in inspect(conn).get_indexes(nom):
                    if idx["unique"] and idx["column_names"] == [champ] and not idx.get("duplicates_constraint"):
                        op.drop_index(idx["name"], table_name=nom)
            for index in table.indexes:
                index.create(conn, checkfirst=True)
        if sqlite and conn.exec_driver_sql("pragma foreign_key_check").first():
            raise RuntimeError("Relations invalides pendant la migration multiboutique")
