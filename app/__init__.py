from flask import Flask, jsonify
from app.config import Config
from app.extensions import db, cors, migrate
import logging
from logging.handlers import RotatingFileHandler
import os
from sqlalchemy import text

def setup_logging(app):
    """Configura logging estructurado para la aplicación"""
    # Crear directorio de logs si no existe (con exist_ok=True para evitar race conditions con Gunicorn)
    log_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    
    # Configurar handler de archivo rotativo
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, 'envaperu.log'),
        maxBytes=10240000,  # 10MB
        backupCount=5
    )
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s [%(name)s] %(message)s'
    ))
    file_handler.setLevel(logging.INFO)
    
    # Configurar logger principal
    logger = logging.getLogger('envaperu')
    logger.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    
    # También agregar al logger de Flask
    app.logger.addHandler(file_handler)
    app.logger.setLevel(logging.INFO)
    
    return logger

def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)

    db.init_app(app)
    migrate.init_app(app, db, compare_type=True)
    cors.init_app(app, origins=app.config['CORS_ORIGINS'])

    from app.services.catalog_image_storage import (
        validate_catalog_image_storage_config,
    )

    validate_catalog_image_storage_config(app.config)

    from app.services.scm_auth import configure_scm_auth

    configure_scm_auth(app)
    
    # Configurar logging
    setup_logging(app)

    # --- IMPORTAR MODELOS ---
    # Es crucial importar los modelos aquí para que SQLAlchemy los registre
    # antes de que cualquier blueprint intente usarlos.
    from app.models import correlativo_catalogo, orden, lote, materiales, recetas, producto, registro, control_peso, scm_catalogos, scm_recepcion, scm_ot, scm_inventory, scm_warehouse, scm_internal_supply, scm_assembly_execution, scm_reproceso, scm_product_onboarding, trabajador, maquina, estacion_pesaje, scm_estacion_acceso, legacy_pesaje, scm_postpesaje_reprint, scm_quality, scm_mesa_inventory, scm_inventario_inicial

    # --- REGISTRO DE RUTAS ---
    from app.api.rutas_produccion import produccion_bp
    from app.api.rutas_catalogo import catalogo_bp
    from app.api.rutas_talonarios import talonarios_bp
    from app.api.rutas_sync import sync_bp
    from app.api.rutas_trabajadores import rutas_trabajadores
    from app.api.rutas_maquinas import rutas_maquinas
    from app.api.rutas_scm import scm_bp
    from app.api.rutas_scm_estaciones_accesos import station_access_bp
    from app.api.rutas_scm_personal_agent import scm_personal_agent_bp
    from app.api.rutas_scm_assistant import scm_assistant_bp
    from app.api.rutas_scm_packaging_reads import scm_packaging_reads_bp
    from app.api.rutas_scm_reproceso import scm_reprocessing_bp
    from app.api.rutas_scm_warehouse import scm_warehouse_bp
    from app.api.rutas_scm_kg_pt import scm_kg_pt_bp
    from app.api.rutas_estaciones_pesaje import (
        integration_station_bp,
        monitoring_station_bp,
    )
    from app.api.rutas_auth import auth_bp
    from app.api.rutas_postpesaje_reimpresion import (
        postpesaje_reprint_bp,
        postpesaje_reprint_station_bp,
    )
    
    # Todo lo que esté en ese archivo empezará con /api
    app.register_blueprint(produccion_bp, url_prefix='/api')
    app.register_blueprint(catalogo_bp, url_prefix='/api')
    app.register_blueprint(rutas_trabajadores)
    app.register_blueprint(rutas_maquinas)
    app.register_blueprint(scm_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(station_access_bp, url_prefix='/api/scm')
    app.register_blueprint(scm_personal_agent_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(scm_assistant_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(scm_packaging_reads_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(scm_reprocessing_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(scm_warehouse_bp, url_prefix='/api/scm/v1')
    from app.api.rutas_mesa_central import mesa_bp
    from app.api.rutas_inventario_c66 import conteo_c66_bp
    from app.api.rutas_inventario_repesaje import repesaje_bp
    app.register_blueprint(conteo_c66_bp, url_prefix='/api/scm/v1/inventario-c66')
    app.register_blueprint(repesaje_bp, url_prefix='/api/scm/v1/inventario')
    app.register_blueprint(mesa_bp, url_prefix='/api/integration/v1/mesa')
    app.register_blueprint(scm_kg_pt_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(talonarios_bp)
    app.register_blueprint(sync_bp, url_prefix='/api')
    app.register_blueprint(
        integration_station_bp,
        url_prefix='/api/integration/v1',
    )
    app.register_blueprint(
        monitoring_station_bp,
        url_prefix='/api/monitoring/v1',
    )
    app.register_blueprint(auth_bp, url_prefix='/api/auth')
    app.register_blueprint(postpesaje_reprint_bp, url_prefix='/api/scm/v1')
    app.register_blueprint(
        postpesaje_reprint_station_bp,
        url_prefix='/api/integration/v1',
    )

    from app.cli import register_scm_commands, register_station_commands

    register_station_commands(app)
    register_scm_commands(app)

    @app.get('/api/health')
    def health_check():
        # Render consulta este endpoint con alta frecuencia. Es una sonda de
        # vida del proceso y deliberadamente no abre una conexión a PostgreSQL.
        return jsonify({'status': 'ok'})

    @app.get('/api/ready')
    def readiness_check():
        try:
            db.session.execute(text('SELECT 1'))
        except Exception:
            db.session.rollback()
            app.logger.exception('Database health check failed')
            return jsonify({'status': 'degraded', 'database': 'unavailable'}), 503

        return jsonify({'status': 'ok', 'database': 'available'})
    
    # --- MANEJADORES DE ERROR GLOBALES ---
    @app.errorhandler(404)
    def not_found_error(error):
        return jsonify({'error': 'Recurso no encontrado', 'status': 404}), 404
    
    @app.errorhandler(500)
    def internal_error(error):
        db.session.rollback()
        app.logger.error(f'Server Error: {error}')
        return jsonify({'error': 'Error interno del servidor', 'status': 500}), 500

    return app
