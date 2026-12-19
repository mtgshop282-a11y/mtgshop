'use strict';
(() => {
const $ = id => document.getElementById(id);
const contexte = document.querySelector('meta[name="mkm-contexte"]').content;
const donnees = JSON.parse($('donnees-caisse').textContent);
const catalogue = new Map(donnees.produits.map(p => [p.id,p]));
const argent = cents => (cents/100).toLocaleString('fr-FR',{minimumFractionDigits:2,maximumFractionDigits:2})+' $';
const cents = somme => Math.round(Number(somme)*100);
const texte = s => String(s ?? '').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').trim();
const lieu = mode => mode === 'depot' ? 'Dépôt' : 'Boutique';
const vide = () => ({lignes:[], client:'', credit:false, avance:'0', lieu:'depot_principal', source:'sur_place'});
const montant = ticket => ticket.lignes.reduce((sum,l) => sum+cents(l.prix)*l.quantite,0);
const empreinte = lignes => lignes.map(l => [l.id,l.produit_id,l.quantite,cents(l.prix)]).sort((a,b)=>a[1]-b[1]||a[0]-b[0]);
function element(tag,contenu,classe='') {
    const e=document.createElement(tag);
    e.textContent=contenu;
    e.className=classe;
    return e;
}
function message(s,classe='danger') {
    $('message').textContent=s;
    $('message').className='alert alert-'+classe;
    $('message').hidden=!s;
}
function bouton(label,action,classe='btn btn-sm btn-outline-primary') {
    const b=element('button',label,classe);
    b.type='button';
    b.onclick=action;
    return b;
}
class Caisse {
    constructor() {
        this.cleLocale='mkm-confirmation-'+contexte;
        this.stockage='mkm-caisse-v1-'+contexte;
        this.version=localStorage.getItem(this.stockage);
        this.etat=JSON.parse(this.version) || {actif:vide(),attente:[],ancien:[]};
        if (!this.version && donnees.panier.length) this.importer(donnees.panier);
        if(this.etat.envoi && !localStorage.getItem(this.cleLocale)){
            localStorage.setItem(this.cleLocale,this.etat.envoi.cle);
        }
        this.brancher();
        this.afficher();
        this.reprise=Boolean(localStorage.getItem(this.cleLocale));
        this.verifierVente();
    }
    get actif(){return this.etat.actif;}
    importer(lignes) {
        this.etat.ancien=empreinte(lignes);
        this.actif.lignes=lignes.map(l=>({produit_id:l.produit_id,nom:l.produit_nom,quantite:l.quantite,prix:l.prix,retrait:'sur_place'}));
        this.sauver();
    }
    async chargerPanier(){
        const r=await fetch('/api/panier/contenu');
        const d=await r.json();
        if (d.success && !this.actif.lignes.length) this.importer(d.panier);
        this.afficher();
    }
    sauver(){
        if (this.version!==localStorage.getItem(this.stockage)) {
            $('poste').disabled=true;
            message('La caisse a changé dans un autre onglet. Rechargez la page.');
            return false;
        }
        const version=JSON.stringify(this.etat);
        try {localStorage.setItem(this.stockage,version);}
        catch {message('Stockage du navigateur indisponible. Vérifiez l’espace libre.');return false;}
        this.version=version;
        return true;
    }
    brancher(){
        $('scan-code').oninput=()=>this.produits();
        $('scan-code').onkeydown=e=>{
            if(e.key!=='Enter') return;
            e.preventDefault();
            const q=e.target.value.trim();
            if(!q) return;
            const p=donnees.produits.find(p=>p.code===q) || (this.resultats.length===1 && this.resultats[0]);
            if(!p) return message('Sélectionnez un article dans la liste ou vérifiez le code.');
            this.ajouter(p);
            e.target.value='';
            this.produits();
        };
        $('source').onchange=()=>{this.actif.source=$('source').value;this.sauver();this.produits();};
        $('attente').onclick=()=>this.file();
        $('suspendre').onclick=()=>{
            if (!this.actif.lignes.length) return;
            this.etat.attente.push(this.actif);
            this.etat.actif=vide();
            this.sauver();this.afficher();
            message('Vente mise en attente sur cet appareil. Stock non réservé.','success');
        };
        $('actualiser').onclick=()=>location.reload();
        $('vider').onclick=()=>{
            if(!confirm('Vider uniquement le panier en cours ?')) return;
            this.etat.actif=vide();
            this.sauver();this.afficher();
        };
        $('aller-panier').onclick=()=>$('panier').scrollIntoView({block:'center'});
        for(const id of ['nom_client','montant_cash','paiement_credit','paiement_comptant','lieu_retrait']){
            $(id).oninput=()=>{
                Object.assign(this.actif,{client:$('nom_client').value,credit:$('paiement_credit').checked,
                    avance:$('montant_cash').value,lieu:$('lieu_retrait').value});
                this.sauver();this.totaux();
            };
        }
        $('finaliserForm').onsubmit=e=>{e.preventDefault();this.valider();};
        $('verifier').onclick=()=>this.verifierVente();
        $('renvoyer').onclick=()=>this.envoyer();
        window.addEventListener('online',()=>this.verifierVente());
        window.addEventListener('storage',e=>{
            if(e.key===this.stockage && e.newValue!==this.version){
                $('poste').disabled=true;
                $('file-caisse').close();
                message('Caisse modifiée dans un autre onglet. Rechargez la page.');
            }
        });
        document.querySelectorAll('[data-fermer]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
        $('ticket').onclose=()=>$('scan-code').focus();
        $('imprimer').onclick=()=>{
            const win=window.open('','_blank');
            if(!win) return window.print();
            win.document.title=$('recu h2').textContent;
            const style=win.document.createElement('style');
            style.textContent='body{font:13px system-ui;margin:4mm;color:black;overflow-wrap:anywhere}.barre{display:flex;justify-content:space-between;gap:5px}.fiche{border-bottom:1px dashed;padding:6px 0;break-inside:avoid}h2{font-size:17px}@page{margin:4mm}';
            win.document.head.append(style);
            win.document.body.append($('recu').cloneNode(true));
            win.onafterprint=()=>win.close();
            win.print();
        };
        document.addEventListener('keydown',e=>{
            if(document.querySelector('dialog[open]') || $('poste').disabled || e.altKey || e.ctrlKey || e.metaKey) return;
            const champ={F2:'scan-code',F4:'nom_client',F8:'btn-finaliser'}[e.key];
            if(champ){e.preventDefault();$(champ).focus();$(champ).select?.();}
        });
    }
    file(){
        const box=$('suspensions');
        box.replaceChildren();
        if(!this.etat.attente.length) box.append(element('p','Aucune vente en attente.'));
        this.etat.attente.forEach((ticket,i)=>{
            const row=element('div','','fiche');
            row.append(element('strong',(ticket.client||'Client de passage')+' · '+argent(montant(ticket))),
                element('p',ticket.lignes.map(l=>l.quantite+' × '+l.nom).join(', '),'small'));
            row.append(bouton('Reprendre',()=>{
                this.etat.attente.splice(i,1);
                if(this.actif.lignes.length) this.etat.attente.push(this.actif);
                this.etat.actif=ticket;
                this.sauver();$('file-caisse').close();this.afficher();message('');
            }),bouton('Supprimer',()=>{
                if(confirm('Supprimer ce panier en attente ?')){
                    this.etat.attente.splice(i,1);this.sauver();this.file();this.totaux();
                }
            },'btn btn-sm btn-link text-danger'));
            box.append(row);
        });
        if(!$('file-caisse').open) $('file-caisse').showModal();
    }
    produits(){
        const q=texte($('scan-code').value);
        this.resultats=donnees.produits.filter(p=>texte(p.nom).includes(q)||texte(p.code).includes(q));
        $('nb-produits').textContent=this.resultats.length;
        const liste=$('produits');
        liste.replaceChildren();
        if(!this.resultats.length) liste.append(element('p','Aucun produit trouvé.','vide'));
        const suite=(debut)=>{
            for(const p of this.resultats.slice(debut,debut+60)){
                const b=bouton('',()=>this.ajouter(p),'ligne');
                b.title='Ajouter en '+lieu(this.actif.source).toLowerCase();
                b.setAttribute('aria-label',b.title+' · '+p.nom);
                b.append(element('span',p.nom),element('span',p.magasin,p.magasin?'':'text-danger'),
                    element('span',p.depot,p.depot?'':'text-danger'),element('span',argent(cents(p.prix)),'fw-bold'),
                    element('i','','fas fa-plus'));
                liste.append(b);
            }
            if(this.resultats.length>debut+60){
                const plus=bouton('Voir plus',()=>{plus.remove();suite(debut+60);});
                liste.append(plus);
            }
        };
        suite(0);
    }
    ajouter(p){
        message('');
        const ligne=this.actif.lignes.find(l=>l.produit_id===p.id && l.retrait===this.actif.source);
        if(ligne) ligne.quantite++;
        else this.actif.lignes.push({produit_id:p.id,nom:p.nom,prix:p.prix,quantite:1,retrait:this.actif.source});
        this.sauver();this.panier();
        $('articles').scrollTop=$('articles').scrollHeight;
    }
    afficher(){
        const t=this.actif;
        $('nom_client').value=t.client;
        $('paiement_credit').checked=t.credit;
        $('paiement_comptant').checked=!t.credit;
        $('montant_cash').value=t.avance;
        $('lieu_retrait').value=t.lieu;
        $('source').value=t.source;
        $('scan-code').value='';
        this.produits();this.panier();
    }
    panier(){
        const box=$('articles');
        box.replaceChildren();
        if(!this.actif.lignes.length) box.append(element('div','Ajoutez un article depuis le catalogue ou scannez son code.','vide'));
        this.actif.lignes.forEach((l,index)=>{
            const row=element('div','','fiche');
            row.innerHTML='<div class="barre"><strong></strong><b></b></div><div class="editer">'+
                '<div><label>Quantité</label><div class="pas"><button aria-label="Diminuer">−</button><input aria-label="Quantité" inputmode="numeric" type="number" min="1" step="1"><button aria-label="Augmenter">+</button></div></div>'+
                '<label>Prix unit. ($)<input type="number" step="0.01" inputmode="decimal"></label>'+
                '<label>Retrait<select><option value="sur_place">Boutique</option><option value="depot">Dépôt</option></select></label>'+
                '<button data-action="supprimer" aria-label="Supprimer cet article" class="text-danger">×</button></div><small class="text-warning-emphasis"></small>';
            row.querySelector('strong').textContent=l.nom;
            const [q,prix]=row.querySelectorAll('input');
            const mode=row.querySelector('select');
            const [moins,plus,retirer]=row.querySelectorAll('button');
            q.value=l.quantite;prix.value=l.prix;mode.value=l.retrait;
            q.oninput=prix.oninput=mode.onchange=()=>{
                l.quantite=Number(q.value);l.prix=prix.value;l.retrait=mode.value;
                this.sauver();this.totaux();
            };
            moins.onclick=()=>{q.value=Math.max(1,l.quantite-1);q.oninput();};
            plus.onclick=()=>{q.value=l.quantite+1;q.oninput();};
            retirer.onclick=()=>{this.actif.lignes.splice(index,1);this.sauver();this.panier();};
            box.append(row);
        });
        this.totaux();
    }
    totaux(){
        const t=this.actif,total=montant(t);
        let depot=0,magasin=0;
        const besoins=new Map();
        for(const l of t.lignes){
            const k=l.produit_id+'-'+l.retrait;
            besoins.set(k,(besoins.get(k)||0)+l.quantite);
            if(l.retrait==='depot') depot+=l.quantite; else magasin+=l.quantite;
        }
        t.lignes.forEach((l,i)=>{
            const row=$('articles').children[i];
            row.querySelector('b').textContent=argent(cents(l.prix)*l.quantite);
            const p=catalogue.get(l.produit_id);
            const dispo=p?.[l.retrait==='depot'?'depot':'magasin'];
            row.querySelector('small').textContent=!p?'Produit indisponible':
                besoins.get(l.produit_id+'-'+l.retrait)>dispo?'Stock affiché insuffisant · '+dispo+' disponible(s). Actualisez si nécessaire.':'';
        });
        $('panier-count').textContent=depot+magasin;
        $('total-panier').textContent=argent(total);
        $('nb-attente').textContent=this.etat.attente.length;
        $('avance').hidden=!t.credit;
        $('montant_cash').disabled=!t.credit;
        $('montant_cash').max=total/100;
        $('montant-credit').textContent=argent(total-cents(t.avance));
        $('retrait').hidden=!depot;
        $('nom_client').required=Boolean(depot||t.credit);
        $('nom_client').placeholder=t.credit?'Sélectionner un client fidèle':depot?'Nom du client':'Client de passage';
        $('indication').textContent=t.credit?'· client fidèle obligatoire':depot?'· obligatoire pour le dépôt':'· facultatif';
        $('repartition').textContent=t.lignes.length?magasin+' en boutique · '+depot+' à retirer au dépôt':'';
        $('suspendre').disabled=$('vider').disabled=$('btn-finaliser').disabled=!t.lignes.length;
        $('aller-panier').hidden=!t.lignes.length;
        $('aller-panier').textContent='Panier · '+argent(total)+' ↓';
    }
    valider(){
        const t=this.actif,nom=t.client.trim();
        const clients=donnees.clients.filter(c=>c.nom.trim().toLowerCase()===nom.toLowerCase());
        const depot=t.lignes.some(l=>l.retrait==='depot');
        if(t.credit && clients.length!==1) return message('Choisissez un client fidèle identifiable pour le crédit.');
        if(depot && (!nom || texte(nom)==='client de passage')) return message('Saisissez le nom du client du dépôt.');
        if(t.lignes.some(l=>!Number.isSafeInteger(l.quantite)||l.quantite<=0||!/^\d+(\.\d{1,2})?$/.test(l.prix)||cents(l.prix)<=0))
            return message('Vérifiez les quantités entières et les prix positifs à deux décimales au maximum.');
        if(!Number.isSafeInteger(montant(t))) return message('Montant invalide.');
        if(!navigator.onLine) return message('Connexion requise pour valider. Le panier reste disponible.');
        return this.finaliserVente({nom_client:nom || 'Client de passage',client_id:clients.length===1?clients[0].id:null,
            paiement_type:t.credit?'credit':'comptant',montant_cash:t.credit?t.avance||0:0,
            lieu_retrait:depot?t.lieu:'magasin'});
    }
    async finaliserVente(data){
        if(this.enCours || !this.actif.lignes.length || $('poste').disabled || !this.sauver()) return;
        if(localStorage.getItem(this.cleLocale)) return this.verifierVente();
        const cle=crypto.randomUUID();
        const articles_caisse=this.actif.lignes.map(({produit_id,prix,quantite,retrait})=>({produit_id,prix,quantite,retrait}));
        this.etat.envoi={cle,data:{...data,articles_caisse,lignes:this.etat.ancien}};
        if(!this.sauver()) return;
        localStorage.setItem(this.cleLocale,cle);
        return this.envoyer();
    }
    async envoyer(){
        const envoi=this.etat.envoi;
        if(this.enCours || !envoi || envoi.cle!==localStorage.getItem(this.cleLocale)) return;
        this.reprise=false;
        this.enCours=true;
        $('poste').disabled=true;
        $('incertain').hidden=true;
        message('Validation de la vente…','info');
        let verifier=false;
        try {
            const r=await fetch('/api/ventes/finaliser',{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':envoi.cle},
                body:JSON.stringify(envoi.data),signal:AbortSignal.timeout(25000)});
            const d=await r.json();
            if(r.ok && d.success) this.confirmer(d,envoi.cle);
            else if(r.status===400 || r.status===404){
                localStorage.removeItem(this.cleLocale);
                delete this.etat.envoi;this.sauver();
                $('poste').disabled=false;
                message(d.message);
            } else verifier=true;
        } catch {verifier=true;}
        finally {this.enCours=false;}
        if(verifier) await this.verifierVente();
    }
    async verifierVente(){
        const cle=localStorage.getItem(this.cleLocale);
        if(!cle || this.enCours) return;
        this.enCours=true;
        $('poste').disabled=true;
        $('incertain').hidden=false;
        $('renvoyer').hidden=true;
        message('');
        try{
            const r=await fetch('/api/ventes/confirmation/'+encodeURIComponent(cle),{cache:'no-store',signal:AbortSignal.timeout(12000)});
            const d=await r.json();
            if(r.ok && d.success) this.confirmer(d,cle);
            else if(r.status===404 && this.etat.envoi?.cle===cle) $('renvoyer').hidden=false;
            else if(r.status===404 && !this.etat.envoi){
                message('Ancienne vente sans confirmation. Contrôlez les factures avant de reprendre.','warning');
                if(confirm('Après vérification des factures, reprendre la caisse sans renvoyer cette ancienne vente ?')){
                    localStorage.removeItem(this.cleLocale);
                    $('incertain').hidden=true;
                    $('poste').disabled=false;
                }
            }
            else message('Vérifiez la dernière facture dans l’historique avant de reprendre.');
        } catch {message('Connexion interrompue. Le panier est conservé.');}
        finally {this.enCours=false;}
    }
    confirmer(d,cle){
        if(localStorage.getItem(this.cleLocale)!==cle) return;
        const nouvelle=this.etat.envoi?.cle===cle;
        if(nouvelle){
            this.etat.actif=vide();
            this.etat.ancien=[];
            delete this.etat.envoi;
            if(!this.sauver()) return;
        }
        localStorage.removeItem(this.cleLocale);
        $('incertain').hidden=true;
        $('poste').disabled=false;
        message('');
        for(const v of d.ventes){
            if(this.reprise) break;
            const p=catalogue.get(v.produit_id);
            if(p){
                const k=v.retrait==='depot'?'depot':'magasin';
                p[k]=Math.max(0,p[k]-v.quantite);
            }
        }
        this.reprise=false;
        this.afficher();
        this.afficherFacture(d);
    }
    afficherFacture(d){
        const f=d.facture,box=$('recu');
        box.replaceChildren($('entete-boutique').content.cloneNode(true));
        box.append(element('h2','Facture #'+f.id,'mt-3'),element('p',f.date_facture+' · '+f.vendeur,'small'),
            element('strong',f.nom_client||'Client de passage'));
        for(const v of d.ventes){
            const ligne=element('div','','fiche');
            ligne.append(element('strong',v.produit_nom+' · '+lieu(v.retrait||f.type_livraison)),
                element('div',v.quantite+' × '+argent(cents(v.prix_unitaire))+' = '+argent(cents(v.montant_total))));
            box.append(ligne);
        }
        const bilan=[['Total',f.montant_total],['Payé',f.montant_cash],['Reste à payer',f.montant_credit]];
        if(f.remise_totale>0) bilan.unshift(['Remise incluse',f.remise_totale]);
        for(const [libelle,valeur] of bilan){
            const row=element('div','','barre mt-2');
            row.append(element('span',libelle),element('strong',argent(cents(valeur))));
            box.append(row);
        }
        if(d.livraison_info) box.append(element('p','Retrait n° '+d.livraison_info.id+' · '+f.lieu_retrait.replaceAll('_',' '),'mt-3'));
        $('ticket').showModal();
    }
}
try {window.panierManager=new Caisse();}
catch(e){$('poste').disabled=true;message('Caisse indisponible. Vérifiez le stockage du navigateur et rechargez la page.');console.error(e);}
})();
