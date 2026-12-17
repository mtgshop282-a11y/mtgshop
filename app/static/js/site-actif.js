(() => {
    const cle = document.querySelector('meta[name="mkm-contexte"]').content;
    const etiquette = document.createElement('span');
    etiquette.textContent = document.querySelector('meta[name="mkm-site"]').content;
    window.etiquetteBoutique = etiquette.innerHTML;
    const local = url => new URL(url, location.href).origin === location.origin;
    const envoyer = window.fetch.bind(window);
    window.fetch = (url, options = {}) => {
        const requete = url instanceof Request;
        if (local(requete ? url.url : url)) {
            const headers = new Headers(options.headers || (requete ? url.headers : undefined));
            headers.set('X-Contexte', cle);
            options = {...options, headers};
        }
        return envoyer(url, options);
    };
    document.addEventListener('formdata', e => {
        if (local(e.target.action) && e.target.method.toLowerCase() === 'post') {
            e.formData.set('_contexte', cle);
        }
    }, true);
    const ouvrir = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(...args) {
        ouvrir.apply(this,args);
        if (local(args[1])) this.setRequestHeader('X-Contexte',cle);
    };
    addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
})();
