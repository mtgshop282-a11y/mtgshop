'use strict';
const texte=new TextEncoder();
let db;
function ouvrirBase(){
    return new Promise((ok,non)=>{
        const req=indexedDB.open('mkm-autonome',1);
        req.onupgradeneeded=()=>req.transaction.abort();
        req.onsuccess=()=>ok(req.result);
        req.onerror=()=>non(req.error);
    });
}
function lireProfils(){
    return new Promise((ok,non)=>{
        const req=db.transaction('profils').objectStore('profils').getAll();
        req.onsuccess=()=>ok(req.result);
        req.onerror=()=>non(req.error);
    });
}
async function deriver(secret,sel){
    const base=await crypto.subtle.importKey('raw',texte.encode(secret),'PBKDF2',false,['deriveKey']);
    return crypto.subtle.deriveKey({name:'PBKDF2',hash:'SHA-256',salt:sel,iterations:600000},base,
        {name:'AES-GCM',length:256},false,['decrypt']);
}

const resultat=document.getElementById('resultat');
const formulaire=document.querySelector('form');
const profil=document.getElementById('profil');
const secret=document.getElementById('secret');
(async()=>{
    db=await ouvrirBase();
    const profils=await lireProfils();
    db.close();
    if (!profils.length) { resultat.textContent='Aucun profil local.'; return; }
    profils.forEach((p,i)=>profil.add(new Option(p.alias,String(i))));
    formulaire.hidden=false;
    profil.onchange=()=>{resultat.textContent='';secret.value='';};
    formulaire.onsubmit=async e=>{
        e.preventDefault();
        const dossier=profils[profil.value];
        resultat.textContent='';
        profil.disabled=true;
        try {
            const cle=await deriver(secret.value,dossier.sel);
            const clair=await crypto.subtle.decrypt({name:'AES-GCM',iv:dossier.iv,additionalData:texte.encode(dossier.id)},cle,dossier.bloc);
            const contenu=JSON.parse(new TextDecoder().decode(clair));
            resultat.textContent=contenu.base.boutique+' · '+contenu.file.length+' ticket(s) en attente. Montants en centimes.\n'+JSON.stringify(contenu.file,null,2);
        } catch {resultat.textContent='Mot de passe incorrect ou données illisibles.';}
        finally {secret.value='';profil.disabled=false;}
    };
})().catch(()=>{resultat.textContent='Aucun profil accessible. Vérifiez le navigateur et l’adresse du site d’origine.';});
