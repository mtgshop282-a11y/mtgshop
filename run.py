import os
from app import create_app

app = create_app(verifier_schema_neon=os.getenv("MKM_NEON_EXISTANT") == "1")

if __name__ == '__main__':
    # En local: lire PORT si défini (Render fournit $PORT), et activer debug via FLASK_DEBUG=1 si besoin
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', '0') == '1'
    app.run(host='0.0.0.0', port=port, debug=debug)