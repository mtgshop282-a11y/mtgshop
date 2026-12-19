"""État de gestion partagé par les vues HTML, PDF et Excel."""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from sqlalchemy import case, func
from .models import (Caisse, CompteBancaire, Factures, Depenses, Paiements,
                     Ventes, ClotureCaisse, Produits, User, db)


def minuit_utc(jour):
    # Factures et dépenses sont enregistrées en UTC, les mouvements en heure locale.
    return datetime.combine(jour, time.min).astimezone(timezone.utc).replace(tzinfo=None)


def jour_local(instant):
    return instant.replace(tzinfo=timezone.utc).astimezone().date()


def construire(avant, debut, stop, utilisateur):
    sections = []
    jours = {debut + timedelta(days=i): [0, 0, 0] for i in range((stop-debut).days)}
    produits = defaultdict(lambda: [0, 0, 0])
    vendeurs = defaultdict(lambda: [0, 0])
    categories = defaultdict(lambda: [0, 0])
    credits, ventes, charges = [], [], []
    totaux = [[0, 0, 0], [0, 0, 0]]
    debut_utc, stop_utc = minuit_utc(avant), minuit_utc(stop)
    # Une ligne par facture, même pour un panier de plusieurs produits.
    # La période précédente ne nécessite que le CA, le coût et les dépenses.
    pivot = minuit_utc(debut)
    actives = (Factures.date_facture >= debut_utc, Factures.date_facture < stop_utc,
               Factures.annulee.is_not(True))
    cout_ligne = Ventes.quantite * func.coalesce(Ventes.prix_achat_unitaire, Produits.prix_achat)
    lignes = db.session.query(Ventes.facture_id, func.sum(cout_ligne).label('cout')).join(
        Produits, Produits.id == Ventes.produit_id).join(Factures, Factures.id == Ventes.facture_id
        ).filter(*actives).group_by(Ventes.facture_id).subquery()
    factures = db.session.query(Factures.id, Factures.date_facture, Factures.nom_client,
        Factures.montant_total, Factures.montant_credit, User.email, lignes.c.cout).outerjoin(
        lignes, lignes.c.facture_id == Factures.id).outerjoin(User, User.id == Factures.vendeur_id
        ).filter(*actives)
    ancien = factures.filter(Factures.date_facture < pivot).with_entities(
        func.sum(Factures.montant_total), func.sum(lignes.c.cout)).one()
    totaux[0][:2] = [v or 0 for v in ancien]
    for f in factures.filter(Factures.date_facture >= pivot).order_by(Factures.date_facture, Factures.id):
        jour = jour_local(f.date_facture)
        cout = f.cout or 0
        totaux[1][0] += f.montant_total
        totaux[1][1] += cout
        jours[jour][0] += f.montant_total
        jours[jour][1] += cout
        vendeur = f.email or "Non attribué"
        vendeurs[vendeur][0] += 1
        vendeurs[vendeur][1] += f.montant_total
        ventes.append((jour, f.id, vendeur, f.montant_total, cout, f.montant_total-cout))
        if f.montant_credit and f.montant_credit > 0:
            credits.append((f.id, f.nom_client, jour, f.montant_credit))
    resume_produits = db.session.query(Produits.id, Produits.nom, func.sum(Ventes.quantite),
        func.sum(Ventes.montant_total), func.sum(cout_ligne)).select_from(Ventes).join(
        Produits, Produits.id == Ventes.produit_id).join(Factures, Factures.id == Ventes.facture_id
        ).filter(*actives, Factures.date_facture >= pivot).group_by(Produits.id, Produits.nom)
    for ident, nom, quantite, ca, cout in resume_produits:
        produits[(ident, nom)] = (quantite, ca, cout)
    totaux[0][2] = db.session.query(func.sum(Depenses.montant)).filter(
        Depenses.date_depense >= debut_utc, Depenses.date_depense < pivot).scalar() or 0
    for d in Depenses.query.filter(Depenses.date_depense >= pivot,
                                   Depenses.date_depense < stop_utc).order_by(Depenses.date_depense):
        jour = jour_local(d.date_depense)
        totaux[int(jour >= debut)][2] += d.montant
        if jour >= debut:
            jours[jour][2] += d.montant
            categorie = d.categorie or "Sans catégorie"
            categories[categorie][0] += 1
            categories[categorie][1] += d.montant
            charges.append((jour, categorie, d.description, d.compte or "Non lié", d.montant))
    def valeurs(t):
        ca, cout, dep = t
        return ca, cout, ca-cout, dep, ca-cout-dep
    precedent, actuel = map(valeurs, totaux)
    noms = ["Chiffre d’affaires", "Coût des ventes", "Marge brute", "Dépenses", "Résultat de gestion"]
    comparaison = [(n, a, b, a-b) for n,a,b in zip(noms, actuel, precedent)]
    sections.append(("Synthèse", ("Indicateur", "Période", "Précédente", "Variation"), comparaison))
    sections.append(("Évolution quotidienne", ("Date", "Ventes", "Coût", "Dépenses", "Résultat"),
                     [(j,a,b,c,a-b-c) for j,(a,b,c) in jours.items()]))
    sections.append(("Produits", ("Produit", "Unités", "Ventes", "Coût", "Marge"),
                     sorted([(nom,q,a,b,a-b) for (_,nom),(q,a,b) in produits.items()], key=lambda x:-x[4])))
    sections.append(("Vendeurs", ("Vendeur", "Factures", "Ventes"),
                     sorted([(n,q,a) for n,(q,a) in vendeurs.items()], key=lambda x:-x[2])))
    sections.append(("Dépenses par catégorie", ("Catégorie", "Nombre", "Montant"),
                     sorted([(n,q,a) for n,(q,a) in categories.items()], key=lambda x:-x[2])))
    if utilisateur.has_permission("gestion_depenses_ordinaires") and utilisateur.has_permission("gestion_depenses_recurrentes"):
        sections.append(("Détail des dépenses", ("Date", "Catégorie", "Libellé", "Compte", "Montant"), charges))
    sections.append(("Factures actives", ("Date", "N°", "Vendeur", "Ventes", "Coût", "Marge"), ventes))
    if utilisateur.has_permission("voir_historique_vente"):
        sections.append(("Créances encore ouvertes", ("N°", "Client", "Facture du", "Solde actuel"), credits))
        autres = Paiements.query.join(Factures).filter(Factures.annulee.is_not(True),
            Paiements.date_paiement >= datetime.combine(debut,time.min),
            Paiements.date_paiement < datetime.combine(stop,time.min),
            ~Paiements.mode_paiement.in_(["cash","comptant","especes","virement"]))
        sections.append(("Paiements hors comptes", ("Date", "Facture", "Mode", "Montant"),
                         [(p.date_paiement,p.facture_id,p.mode_paiement,p.montant) for p in autres]))
    flux, journal = [], []
    for nom, modele, droit in [("Caisse", Caisse, "gestion_caise"), ("Banque", CompteBancaire, "gestion_banque")]:
        if not utilisateur.has_permission(droit):
            continue
        limite = datetime.combine(debut,time.min)
        variation = case((modele.type_transaction.in_(("entree","depot")), modele.montant),
                         else_=-modele.montant)
        ouverture = db.session.query(func.sum(variation)).filter(modele.date_transaction < limite).scalar() or 0
        entrees = sorties = clients = 0
        compte = (case((modele.vendeur_id.is_(None), "Principale"),
                       else_="Vendeur #" + db.cast(modele.vendeur_id, db.String))
                  if modele is Caisse else db.literal("Banque"))
        mouvements = db.session.query(modele.date_transaction, modele.facture_id,
            compte.label("compte"), modele.reference, modele.operateur,
            modele.description, variation.label('variation')).filter(
            modele.date_transaction >= limite, modele.date_transaction < datetime.combine(stop,time.min))
        for m in mouvements:
            signe = m.variation
            # Une remise ou une avance change de détenteur sans changer les espèces de la boutique.
            if not (modele is Caisse and (m.reference or "").startswith("C")):
                entrees += max(0,signe)
                sorties += max(0,-signe)
            if m.facture_id:
                clients += signe
            libelle = m.description or ""
            if m.reference:
                libelle += " · " + m.reference[:12]
            if m.operateur:
                libelle += " · " + m.operateur
            journal.append((m.date_transaction, m.compte, m.facture_id or "—", libelle, signe))
        flux.append((nom, ouverture, entrees, sorties, ouverture+entrees-sorties, clients))
    if flux:
        sections.insert(1, ("Trésorerie", ("Compte","Ouverture","Entrées","Sorties","Solde final","Net factures"), flux))
        sections.append(("Journal de trésorerie", ("Date","Compte","Facture","Libellé","Variation"),
                         sorted(journal, key=lambda x:x[0])))
    if utilisateur.has_permission("gestion_caise"):
        controles = ClotureCaisse.query.filter(ClotureCaisse.date >= datetime.combine(debut,time.min),
            ClotureCaisse.date < datetime.combine(stop,time.min)).order_by(ClotureCaisse.date)
        sections.append(("Clôtures", ("Date","Attendu","Compté","Écart","Opérateur","Motif","Caisse"),
                         [(c.date,c.attendu,c.compte,c.compte-c.attendu,c.operateur,c.motif, f"Vendeur #{c.vendeur_id}" if c.vendeur_id else "Principale") for c in controles]))
    # Afficher le détail quotidien sur un mois et regrouper les plages longues.
    tendance = defaultdict(lambda: [0, 0])
    for jour, (ca, cout, dep) in jours.items():
        ligne = tendance[jour.strftime("%d/%m" if len(jours) <= 31 else "%m/%Y")]
        ligne[0] += ca
        ligne[1] += ca-cout-dep
    plafond = max(abs(x) for ligne in tendance.values() for x in ligne) or 1
    graphe = [(j, a, b, float(a*100/plafond), float(abs(b)*100/plafond))
              for j,(a,b) in tendance.items()]
    return sections, [comparaison[i] for i in (0,2,3,4)], graphe


def exporter_excel(titre, sections):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    classeur = Workbook()
    classeur.remove(classeur.active)
    for nom, entetes, lignes in sections:
        feuille = classeur.create_sheet(nom)
        feuille.append(["MKM Shop · " + titre + " · USD"])
        feuille.merge_cells(start_row=1,end_row=1,start_column=1,end_column=len(entetes))
        feuille.append(entetes)
        feuille.freeze_panes = "A3"
        for numero, ligne in enumerate(lignes, 3):
            feuille.append(ligne)
            for i in range(1, len(ligne)+1):
                cellule = feuille.cell(numero, i)
                if isinstance(cellule.value,str):
                    cellule.data_type = "s"
                elif isinstance(cellule.value,Decimal) or entetes[cellule.column-1] in ("Montant","Résultat","Ventes","Marge","Coût","Dépenses","Variation","Période","Précédente"):
                    cellule.number_format = '#,##0.00;[Red](#,##0.00);0.00'
        for ligne in (feuille[1],feuille[2]):
            for cellule in ligne:
                cellule.font = Font(bold=True,color="FFFFFF")
                cellule.fill = PatternFill("solid",fgColor="16335A" if cellule.row==1 else "116A72")
        for i, nom_col in enumerate(entetes,1):
            feuille.column_dimensions[get_column_letter(i)].width = 40 if nom_col in ("Indicateur","Produit","Client","Vendeur","Opérateur","Libellé","Motif") else 22
        feuille.auto_filter.ref = f"A2:{get_column_letter(len(entetes))}{len(lignes)+2}"
    fichier = BytesIO()
    classeur.save(fichier)
    fichier.seek(0)
    return fichier


def exporter_pdf(titre, sections):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, LongTable, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from xml.sax.saxutils import escape
    fichier = BytesIO()
    doc = SimpleDocTemplate(fichier,pagesize=landscape(A4),leftMargin=34,rightMargin=34,topMargin=42,bottomMargin=38)
    styles = getSampleStyleSheet()
    corps = styles["BodyText"]
    corps.fontSize = 9
    def valeur(v):
        if isinstance(v,datetime):
            return v.strftime("%d/%m/%Y %H:%M")
        if isinstance(v,Decimal):
            return format(v,",.2f").replace(","," ")
        return Paragraph(escape(str(v)),corps)
    def pied(canvas, doc):
        canvas.setFont("Helvetica",9)
        canvas.drawString(34,20,"MKM Shop   /   " + titre + "   /   USD")
        canvas.drawRightString(805,20,f"Page {doc.page}")
    elements = [Paragraph("Rapport de gestion · USD", styles["Title"]), Paragraph(escape(titre), styles["Heading2"])]
    for nom, entetes, lignes in sections:
        elements.append(Paragraph(nom,styles["Heading2"]))
        if not lignes:
            elements.append(Paragraph("Aucune opération.",corps))
            continue
        poids = [2 if n in ("Libellé","Opérateur","Produit","Vendeur","Motif","Indicateur") else 1 for n in entetes]
        tableau = LongTable([entetes]+[[valeur(v) for v in l] for l in lignes],
                            colWidths=[750*p/sum(poids) for p in poids], repeatRows=1)
        tableau.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#16335A")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTSIZE",(0,0),(-1,-1),9),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#EFF5FA")])]))
        elements.extend([tableau,Spacer(1,10)])
    doc.build(elements,onFirstPage=pied,onLaterPages=pied)
    fichier.seek(0)
    return fichier
