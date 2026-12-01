import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urljoin, urlparse

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError

from colorimetria import PERFILES, RespuestasInvalidas, clasificar, paleta_de_estacion
from extensions import db, limiter
from models import Guardarropa, Like, Mensaje, Publicacion, PrendaCatalogo, Reporte, TestResult, User
from services.email_service import (
    enviar_correo_confirmacion,
    enviar_correo_recuperacion,
    huella_password,
    verificar_token,
    verificar_token_reset,
)
from services.gemini_service import generar_recomendacion_colorimetria, responder_chat_estilista
from services.imagen_service import eliminar_imagen, id_desde_url, subir_imagen, tipo_imagen

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LIMITE_PREGUNTAS_INVITADO = 3
MAX_PREGUNTA = 500
MAX_DESCRIPCION = 500
UMBRAL_REPORTES = 3  # reportes de personas distintas para ocultar una publicación del feed
MAX_MENSAJE = 1000
LIMITE_EDICION_SEGUNDOS = 900  # 15 minutos para editar o eliminar mensajes
ESTACIONES_CATALOGO = ["Primavera", "Verano", "Otoño", "Invierno", "Neutro"]
MOTIVOS_REPORTE = {
    "inapropiado": "Contenido inapropiado",
    "spam": "Spam",
    "no_outfit": "No es un outfit",
    "otro": "Otro",
}
CATEGORIAS = {'Superior', 'Inferior', 'Abrigo', 'Calzado', 'Accesorios'}


def _url_segura(destino):
    """Evita open-redirect: solo se aceptan destinos dentro del mismo sitio."""
    if not destino:
        return False
    base = urlparse(request.host_url)
    objetivo = urlparse(urljoin(request.host_url, destino))
    return objetivo.scheme in ("http", "https") and base.netloc == objetivo.netloc


def _completar_diagnostico(datos):
    """Genera la recomendación de IA (con respaldo local), la guarda en sesión y, si hay
    usuario autenticado, persiste el resultado. Idempotente: si ya existe, no repite."""
    if "recomendacion_ia" in datos:
        return datos

    try:
        datos["recomendacion_ia"] = generar_recomendacion_colorimetria(
            datos.get("estacion", ""), datos.get("subtono", ""), datos.get("respuestas", {})
        )
    except Exception as e:
        current_app.logger.error(f"Error llamando a Gemini IA: {e}")
        datos["recomendacion_ia"] = (
            "Tu paleta ha sido procesada exitosamente. Te recomendamos favorecer las prendas "
            "que potencien el contraste y la temperatura natural de tu rostro."
        )

    session["ultimo_resultado"] = datos
    session.modified = True

    if current_user.is_authenticated:
        try:
            db.session.add(
                TestResult(
                    user_id=current_user.id,
                    respuestas=datos.get("respuestas", {}),
                    subtono=datos.get("subtono", ""),
                    estacion=datos.get("estacion", ""),
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
    return datos


def _contexto_ia_usuario():
    """Construye el contexto de colorimetría (sesión + historial en BD + guardarropa) para el chat IA."""
    contexto = dict(session.get("ultimo_resultado") or {})

    if not current_user.is_authenticated:
        return contexto or None

    resultados = current_user.resultados.limit(5).all()
    if resultados:
        ultimo = resultados[0]
        if not contexto.get("estacion"):
            contexto["estacion"] = ultimo.estacion
            contexto["subtono"] = ultimo.subtono
            contexto["paleta"] = paleta_de_estacion(ultimo.estacion)
            contexto["respuestas"] = ultimo.respuestas

        contexto["historial_tests"] = [
            {
                "fecha": r.created_at.strftime("%d/%m/%Y"),
                "estacion": r.estacion,
                "subtono": r.subtono,
                "respuestas": r.respuestas,
            }
            for r in resultados
        ]

    contexto["usuario"] = {
        "nombre": current_user.nombre,
        "color_ojos": current_user.color_ojos,
        "color_cabello": current_user.color_cabello,
    }

    prendas = (
        current_user.prendas.order_by(Guardarropa.fecha_creacion.desc())
        .limit(25)
        .all()
    )
    if prendas:
        contexto["guardarropa"] = [
            {"nombre": p.nombre, "categoria": p.categoria} for p in prendas
        ]

    return contexto or None


def register_routes(app):
    @app.route("/")
    def index():
        return render_template("index.html")

    # ---------- TEORÍA Y HERRAMIENTAS DE COLOR ----------
    @app.route("/colorwheel")
    def colorwheel():
        return render_template("colorwheel.html")

    # ---------- AUTENTICACIÓN Y RECUPERACIÓN ----------
    @app.route("/registro", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for("index"))

        if request.method == "POST":
            nombre = request.form.get("nombre", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            confirmar = request.form.get("confirmar", "")

            errores = []
            if not request.form.get("acepto"):
                errores.append("Debes aceptar el aviso de privacidad para crear tu cuenta.")
            if not 2 <= len(nombre) <= 80:
                errores.append("El nombre debe tener entre 2 y 80 caracteres.")
            if not EMAIL_RE.match(email) or len(email) > 120:
                errores.append("Ingresa un correo electrónico válido.")
            if len(password) < 8:
                errores.append("La contraseña debe tener al menos 8 caracteres.")
            if password != confirmar:
                errores.append("Las contraseñas no coinciden.")
            if not errores and db.session.scalar(select(User).filter_by(email=email)):
                errores.append("Ya existe una cuenta con ese correo.")

            if not errores:
                usuario = User(nombre=nombre, email=email, is_confirmed=False)
                usuario.set_password(password)
                db.session.add(usuario)
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    errores.append("Ya existe una cuenta con ese correo.")
                else:
                    if not current_app.config.get("REQUIRE_EMAIL_CONFIRMATION", True):
                        usuario.is_confirmed = True
                        db.session.commit()
                        flash(f"¡Cuenta creada, {usuario.nombre}! Ya puedes iniciar sesión.", "info")
                    elif current_app.debug and not current_app.config.get("MAIL_USERNAME"):
                        # Desarrollo sin SMTP configurado: se confirma la cuenta para poder probar
                        usuario.is_confirmed = True
                        db.session.commit()
                        current_app.logger.warning("MAIL_USERNAME no configurado: cuenta confirmada automáticamente (solo desarrollo).")
                        flash(f"¡Cuenta creada, {usuario.nombre}! (modo desarrollo: ya puedes iniciar sesión)", "info")
                    else:
                        try:
                            enviar_correo_confirmacion(usuario.email, usuario.nombre)
                            flash(
                                f"¡Cuenta creada con éxito, {usuario.nombre}! Revisa tu correo (y la carpeta de spam) para activar tu cuenta antes de iniciar sesión.",
                                "info",
                            )
                        except Exception as e:
                            current_app.logger.error(f"No se pudo enviar el correo de confirmación a {usuario.email}: {e}")
                            flash(
                                "Tu cuenta fue creada, pero no pudimos enviar el correo de verificación. "
                                "Intenta iniciar sesión y usa «Reenviar correo de confirmación».",
                                "warning",
                            )

                    return redirect(url_for("login"))

            for e in errores:
                flash(e, "error")
            return render_template("auth.html", modo="register", nombre=nombre, email=email), 400

        return render_template("auth.html", modo="register")

    @app.route("/confirmar/<token>")
    def confirmar_cuenta(token):
        email = verificar_token(token, salt="email-confirm-salt", max_age=86400)
        if not email:
            flash("El enlace de confirmación es inválido o ha expirado.", "error")
            return redirect(url_for("login"))

        usuario = db.session.scalar(select(User).filter_by(email=email))
        if usuario:
            if usuario.is_confirmed:
                flash("Tu cuenta ya había sido confirmada previamente.", "info")
            else:
                usuario.is_confirmed = True
                db.session.commit()
                flash("¡Tu cuenta ha sido activada con éxito!", "success")

        return redirect(url_for("index"))

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit("10 per 15 minutes", methods=["POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("index"))

        next_url = request.values.get("next", "")

        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            usuario = db.session.scalar(select(User).filter_by(email=email))

            if usuario is None or not usuario.check_password(password):
                flash("Correo o contraseña incorrectos.", "error")
                return render_template("auth.html", modo="login", email=email, next_url=next_url), 401

            if not usuario.is_confirmed and not current_app.config.get("REQUIRE_EMAIL_CONFIRMATION", True):
                usuario.is_confirmed = True  # cuentas creadas antes de desactivar la confirmación
                db.session.commit()
            if not usuario.is_confirmed:
                flash("Por favor, confirma tu correo electrónico antes de iniciar sesión.", "warning")
                return render_template("auth.html", modo="login", email=email, next_url=next_url, sin_confirmar=True), 403

            login_user(usuario)
            flash(f"Hola de nuevo, {usuario.nombre}.", "success")
            return redirect(next_url if _url_segura(next_url) else url_for("index"))

        return render_template("auth.html", modo="login", next_url=next_url)

    @app.route("/reenviar-confirmacion", methods=["POST"])
    @limiter.limit("5 per hour")
    def reenviar_confirmacion():
        email = request.form.get("email", "").strip().lower()
        usuario = db.session.scalar(select(User).filter_by(email=email)) if email else None
        if usuario and not usuario.is_confirmed:
            try:
                enviar_correo_confirmacion(usuario.email, usuario.nombre)
            except Exception as e:
                current_app.logger.error(f"No se pudo reenviar la confirmación a {usuario.email}: {e}")
        # Respuesta uniforme para no revelar qué correos existen
        flash("Si la cuenta existe y está pendiente, te enviamos un nuevo correo de confirmación.", "info")
        return redirect(url_for("login"))

    # ---------- RECUPERACIÓN DE CONTRASEÑA ----------
    @app.route("/forgot-password", methods=["GET", "POST"])
    @limiter.limit("5 per hour", methods=["POST"])
    def forgot_password():
        if current_user.is_authenticated:
            return redirect(url_for("index"))

        if request.method == "POST":
            identity = request.form.get("identity", "").strip()

            if identity:
                # Solo por correo: el nombre no es único y permitiría mandar correos a terceros
                usuario = db.session.scalar(select(User).filter_by(email=identity.lower()))

                if usuario:
                    try:
                        enviar_correo_recuperacion(usuario)
                    except Exception as e:
                        current_app.logger.error(f"Error al enviar correo de recuperación: {e}")

            # Respuesta uniforme por seguridad para evitar enumeración de usuarios
            flash(
                "Si la cuenta existe en nuestro sistema, recibirás un enlace de recuperación en tu correo electrónico.",
                "info",
            )
            return redirect(url_for("login"))

        return render_template("forgot_password.html")

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def resetear_password(token):
        email, huella = verificar_token_reset(token)
        usuario = db.session.scalar(select(User).filter_by(email=email)) if email else None
        if not usuario or huella != huella_password(usuario):
            flash("El enlace para restablecer la contraseña es inválido, ya se usó o ha expirado.", "error")
            return redirect(url_for("login"))

        if request.method == "POST":
            password = request.form.get("password", "")
            confirmar = request.form.get("confirmar", "")

            if len(password) < 8 or password != confirmar:
                flash("Las contraseñas deben tener al menos 8 caracteres y coincidir.", "error")
                return render_template("reset_password.html", token=token), 400

            usuario.set_password(password)  # cambia la huella: el enlace ya no sirve
            db.session.commit()
            flash("Tu contraseña ha sido actualizada correctamente.", "success")
            return redirect(url_for("login"))

        return render_template("reset_password.html", token=token)

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout():
        logout_user()
        session.pop("ultimo_resultado", None)
        flash("Cerraste sesión correctamente.", "success")
        return redirect(url_for("index"))

    # ---------- PERFIL DE USUARIO Y CONFIGURACIÓN ----------
    @app.route("/perfil", methods=["GET", "POST"])
    @login_required
    def perfil():
        if request.method == "POST":
            nombre = request.form.get("nombre", "").strip()
            color_ojos = request.form.get("color_ojos", "").strip()
            color_cabello = request.form.get("color_cabello", "").strip()
            biografia = request.form.get("biografia", "").strip()

            if 2 <= len(nombre) <= 80:
                current_user.nombre = nombre
                current_user.color_ojos = color_ojos
                current_user.color_cabello = color_cabello
                current_user.biografia = biografia

                db.session.commit()
                flash("Perfil actualizado correctamente.", "success")
                return redirect(url_for("perfil"))
            else:
                flash("El nombre debe tener entre 2 y 80 caracteres.", "error")

        return render_template("perfil.html")

    # ---------- PRIVACIDAD Y CUENTA ----------
    @app.route("/privacidad")
    def privacidad():
        return render_template("privacidad.html", contacto=current_app.config.get("CONTACT_EMAIL"))

    @app.route("/cuenta/eliminar", methods=["GET", "POST"])
    @login_required
    @limiter.limit("5 per hour", methods=["POST"])
    def eliminar_cuenta():
        if request.method == "GET":
            return render_template("eliminar_cuenta.html")

        if not current_user.check_password(request.form.get("password", "")):
            flash("La contraseña no es correcta.", "error")
            return redirect(url_for("eliminar_cuenta"))
        if request.form.get("confirmacion", "").strip().upper() != "ELIMINAR":
            flash("Escribe ELIMINAR para confirmar.", "error")
            return redirect(url_for("eliminar_cuenta"))

        usuario = db.session.get(User, current_user.id)
        uid = usuario.id
        fotos_comunidad = [p.imagen_id for p in usuario.publicaciones if not p.original_id]
        fotos_guardarropa = [prenda.imagen for prenda in usuario.prendas]

        # Lo que no se borra solo en cascada
        db.session.execute(Like.__table__.delete().where(Like.usuario_id == uid))
        db.session.execute(Reporte.__table__.delete().where(Reporte.usuario_id == uid))
        db.session.execute(
            Mensaje.__table__.delete().where((Mensaje.remitente_id == uid) | (Mensaje.destinatario_id == uid))
        )
        db.session.execute(
            PrendaCatalogo.__table__.update().where(PrendaCatalogo.creado_por == uid).values(creado_por=None)
        )
        logout_user()
        db.session.delete(usuario)  # resultados, guardarropa y publicaciones (con sus republicaciones) en cascada
        db.session.commit()
        # Mensajes de otras personas que adjuntaban publicaciones que ya no existen
        db.session.execute(
            Mensaje.__table__.update()
            .where(Mensaje.publicacion_id.is_not(None), Mensaje.publicacion_id.not_in(select(Publicacion.id)))
            .values(publicacion_id=None)
        )
        db.session.commit()

        for imagen_id in fotos_comunidad:
            eliminar_imagen(imagen_id)
        for url in fotos_guardarropa:
            if not _imagen_en_uso(url):
                eliminar_imagen(id_desde_url(url, "guardarropa"))
        session.clear()
        flash("Tu cuenta y tus datos fueron eliminados. ¡Gracias por haber sido parte!", "success")
        return redirect(url_for("index"))

    # ---------- TEST DE COLORIMETRÍA ----------
    @app.route("/test", methods=["GET", "POST"])
    def test():
        if request.method == "POST":
            try:
                resultado = clasificar(request.form)
                session["ultimo_resultado"] = resultado
                session.modified = True
                return render_template("procesando.html")
            except RespuestasInvalidas as e:
                flash(str(e), "error")
                return redirect(url_for("test"))

        return render_template("test.html")

    @app.route("/resultado")
    def resultado():
        datos = session.get("ultimo_resultado")
        if not datos:
            flash("Primero realiza el test de colorimetría.", "info")
            return redirect(url_for("test"))

        datos = _completar_diagnostico(datos)

        return render_template(
            "resultado.html",
            estacion=datos.get("estacion", ""),
            subtono=datos.get("subtono", ""),
            descripcion=datos.get("descripcion", ""),
            paleta=datos.get("paleta", []),
            recomendacion_ia=datos.get("recomendacion_ia", ""),
        )

    @app.route("/api/generar-diagnostico", methods=["POST"])
    def generar_diagnostico_api():
        datos = session.get("ultimo_resultado")
        if not datos:
            return jsonify({"success": False, "error": "No hay test pendiente"}), 400

        _completar_diagnostico(datos)
        return jsonify({"success": True})

    # ---------- API CHAT FLOTANTE DE IA ----------
    @app.route("/api/chat-ia", methods=["POST"])
    @limiter.limit(lambda: "30 per hour" if current_user.is_authenticated else "10 per day")
    def chat_ia():
        data = request.get_json(silent=True) or {}
        pregunta = str(data.get("pregunta", "")).strip()[:MAX_PREGUNTA]

        if not pregunta:
            return jsonify({"error": "La pregunta no puede estar vacía"}), 400

        if not current_user.is_authenticated:
            preguntas_realizadas = session.get("preguntas_ia_count", 0)

            if preguntas_realizadas >= LIMITE_PREGUNTAS_INVITADO:
                return jsonify({
                    "limite_alcanzado": True,
                    "mensaje": f"Has alcanzado el límite de {LIMITE_PREGUNTAS_INVITADO} consultas gratuitas. ¡Inicia sesión para chatear sin restricciones!"
                }), 403

            session["preguntas_ia_count"] = preguntas_realizadas + 1

        respuesta = responder_chat_estilista(pregunta, _contexto_ia_usuario())

        preguntas_restantes = None
        if not current_user.is_authenticated:
            preguntas_restantes = LIMITE_PREGUNTAS_INVITADO - session["preguntas_ia_count"]

        return jsonify({
            "respuesta": respuesta,
            "modelo": "gemini-3.5-flash-lite",
            "preguntas_restantes": preguntas_restantes,
            "limite_alcanzado": False
        })

    # ---------- HISTORIAL ----------
    @app.route("/historial")
    @login_required
    def historial():
        resultados = current_user.resultados.all()
        return render_template("historial.html", resultados=resultados, perfiles=PERFILES)

    @app.route("/historial/eliminar/<int:id>", methods=["POST"])
    @login_required
    def eliminar_historial(id):
        resultado = db.session.scalar(
            select(TestResult).filter_by(id=id, user_id=current_user.id)
        )
        if resultado:
            db.session.delete(resultado)
            db.session.commit()
            flash("Registro eliminado del historial.", "success")
        return redirect(url_for("historial"))

    # ---------- GUARDARROPA ----------
    @app.route('/guardarropa')
    @login_required
    def guardarropa():
        prendas = Guardarropa.query.filter_by(usuario_id=current_user.id).order_by(Guardarropa.fecha_creacion.desc()).all()
        return render_template(
            'guardarropa.html',
            de_coleccion=[p for p in prendas if p.origen == 'coleccion'],
            propias=[p for p in prendas if p.origen != 'coleccion'],
        )

    @app.route("/guardarropa/eliminar/<int:id>", methods=["POST"])
    @login_required
    def eliminar_prenda(id):
        prenda = db.session.scalar(select(Guardarropa).filter_by(id=id, usuario_id=current_user.id))
        if not prenda:
            flash("Prenda no encontrada.", "error")
            return redirect(url_for("guardarropa"))

        imagen_id = id_desde_url(prenda.imagen, "guardarropa")
        db.session.delete(prenda)
        db.session.commit()
        # Las prendas copiadas del catálogo comparten foto: solo se borra si nadie más la usa
        if not _imagen_en_uso(prenda.imagen):
            eliminar_imagen(imagen_id)
        flash("Prenda eliminada.", "success")
        return redirect(url_for("guardarropa"))

    # ---------- CATÁLOGO Y PANEL DE ADMINISTRACIÓN ----------
    def _es_admin():
        return (
            current_user.is_authenticated
            and current_user.is_confirmed
            and current_user.email.lower() in current_app.config.get("ADMIN_EMAILS", set())
        )

    @app.context_processor
    def datos_admin():
        return {"es_admin": _es_admin()}

    def admin_required(vista):
        @wraps(vista)
        @login_required
        def envoltura(*args, **kwargs):
            if not _es_admin():
                abort(404)  # no revela que el panel existe
            return vista(*args, **kwargs)
        return envoltura

    def _imagen_en_uso(url, excepto_catalogo_id=None):
        """¿Otra prenda (de guardarropa o del catálogo) usa esta misma foto?"""
        if db.session.scalar(select(func.count(Guardarropa.id)).where(Guardarropa.imagen == url)):
            return True
        consulta = select(func.count(PrendaCatalogo.id)).where(PrendaCatalogo.imagen_url == url)
        if excepto_catalogo_id:
            consulta = consulta.where(PrendaCatalogo.id != excepto_catalogo_id)
        return bool(db.session.scalar(consulta))

    def _estacion_base(texto):
        """'Invierno (Subtono Frío - ...)' -> 'Invierno'; la paleta neutra -> 'Neutro'."""
        for e in ESTACIONES_CATALOGO:
            if texto and texto.startswith(e):
                return e
        return "Neutro"

    def _normalizar_estacion(valor):
        """Acepta 'otono', 'Otoño', 'INVIERNO'... y devuelve el nombre oficial (o '')."""
        quitar = str.maketrans("áéíóúñ", "aeioun")
        for e in ESTACIONES_CATALOGO:
            if valor.strip().lower().translate(quitar) == e.lower().translate(quitar):
                return e
        return ""

    def _leer_datos_prenda(form):
        """Valida el formulario del panel. Devuelve (datos, error)."""
        nombre = form.get("nombre", "").strip()[:100]
        categoria = form.get("categoria", "")
        estacion = form.get("estacion", "")
        if not nombre:
            return None, "Escribe el nombre de la prenda."
        if categoria not in CATEGORIAS:
            return None, "Elige una categoría válida."
        if estacion not in ESTACIONES_CATALOGO:
            return None, "Elige una estación válida."
        precio = None
        bruto = form.get("precio", "").strip().replace(",", ".")
        if bruto:
            try:
                precio = Decimal(bruto)
                if not (0 <= precio < Decimal("10000000")):
                    raise InvalidOperation
                precio = precio.quantize(Decimal("0.01"))
            except InvalidOperation:
                return None, "El precio no es válido."
        enlace = form.get("enlace_compra", "").strip()
        if enlace and (len(enlace) > 500 or urlparse(enlace).scheme not in ("http", "https") or not urlparse(enlace).netloc):
            return None, "El enlace de compra debe empezar con http:// o https://."
        return {
            "nombre": nombre,
            "categoria": categoria,
            "estacion": estacion,
            "colores": form.get("colores", "").strip()[:120] or None,
            "precio": precio,
            "sucursal": form.get("sucursal", "").strip()[:100] or None,
            "enlace_compra": enlace or None,
        }, None

    @app.route("/catalogo")
    def catalogo_antiguo():
        return redirect(url_for("colecciones", **request.args), code=301)

    def _visibles_en_comunidad(consulta):
        """Oculta lo reportado (salvo para su autor/a) y las republicaciones de originales ocultos."""
        if current_user.is_authenticated:
            return consulta.where(
                (Publicacion.id.not_in(_ids_ocultos()) & _original_visible())
                | (Publicacion.usuario_id == current_user.id)
            )
        return consulta.where(Publicacion.id.not_in(_ids_ocultos()), _original_visible())

    def _mias_de(prendas):
        """URLs de las prendas de la lista que la persona ya tiene en su guardarropa."""
        if not (current_user.is_authenticated and prendas):
            return set()
        return set(db.session.scalars(
            select(Guardarropa.imagen).where(
                Guardarropa.usuario_id == current_user.id, Guardarropa.imagen.in_([p.imagen_url for p in prendas])
            )
        ).all())

    @app.route("/colecciones")
    def colecciones():
        """Colecciones: la ropa que suben las sucursales (ver panel de administración)."""
        pagina = request.args.get("pagina", 1, type=int)
        estacion = _normalizar_estacion(request.args.get("estacion", ""))
        categoria = request.args.get("categoria", "")
        consulta = select(PrendaCatalogo).where(PrendaCatalogo.activa.is_(True))
        ultimo = current_user.resultados.first() if current_user.is_authenticated else None
        mi_base = _estacion_base(ultimo.estacion) if ultimo else None
        para_mi = bool(mi_base) and request.args.get("para_mi") == "1"
        if para_mi:
            estacion = ""
            consulta = consulta.where(PrendaCatalogo.estacion.in_([mi_base, "Neutro"]))
        elif estacion:
            consulta = consulta.where(PrendaCatalogo.estacion == estacion)
        if categoria in CATEGORIAS:
            consulta = consulta.where(PrendaCatalogo.categoria == categoria)
        else:
            categoria = ""
        orden = [PrendaCatalogo.created_at.desc(), PrendaCatalogo.id.desc()]
        if mi_base:  # las que combinan con la paleta de la persona van primero
            orden.insert(0, case((PrendaCatalogo.estacion.in_([mi_base, "Neutro"]), 0), else_=1))
        prendas = db.paginate(consulta.order_by(*orden), page=pagina, per_page=12, error_out=False)
        return render_template(
            "colecciones.html", prendas=prendas, estacion=estacion, categoria=categoria, mias=_mias_de(prendas.items),
            estaciones=ESTACIONES_CATALOGO, categorias=sorted(CATEGORIAS),
            mi_estacion=ultimo.estacion if ultimo else None, mi_base=mi_base, para_mi=para_mi,
            mi_paleta=paleta_de_estacion(ultimo.estacion) if ultimo else [],
        )

    @app.route("/buscar")
    @limiter.limit("60 per minute")
    def buscar():
        """Búsqueda en usuarios, colecciones (prendas) y comunidad (outfits)."""
        q = " ".join(request.args.get("q", "").split())[:60]
        terminos = [x for x in q.split(" ") if len(x) >= 2][:5]
        usuarios, prendas, publicaciones = [], [], []
        if terminos:
            def patron(x):
                return "%" + x.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

            filtros_usuario, filtros_prenda, filtros_pub = [], [], []
            for x in terminos:  # cada palabra debe aparecer en algún campo
                like = patron(x)
                filtros_usuario.append(User.nombre.ilike(like, escape="\\"))
                filtros_prenda.append(or_(*[
                    c.ilike(like, escape="\\")
                    for c in (PrendaCatalogo.nombre, PrendaCatalogo.categoria, PrendaCatalogo.estacion,
                              PrendaCatalogo.colores, PrendaCatalogo.sucursal)
                ]))
                filtros_pub.append(or_(Publicacion.descripcion.ilike(like, escape="\\"),
                                       Publicacion.estacion.ilike(like, escape="\\")))

            usuarios = db.session.scalars(
                select(User).where(User.is_confirmed.is_(True), *filtros_usuario)
                .order_by(User.nombre).limit(12)
            ).all()
            prendas = db.session.scalars(
                select(PrendaCatalogo).where(PrendaCatalogo.activa.is_(True), *filtros_prenda)
                .order_by(PrendaCatalogo.created_at.desc(), PrendaCatalogo.id.desc()).limit(24)
            ).all()
            publicaciones = db.session.scalars(
                _visibles_en_comunidad(select(Publicacion).where(*filtros_pub))
                .order_by(Publicacion.created_at.desc(), Publicacion.id.desc()).limit(6)
            ).all()

        ultimo = current_user.resultados.first() if current_user.is_authenticated else None
        return render_template(
            "buscar.html", q=q, buscado=bool(terminos), usuarios=usuarios, prendas=prendas,
            publicaciones=publicaciones, mias=_mias_de(prendas),
            mi_base=_estacion_base(ultimo.estacion) if ultimo else None,
            **_contexto_tarjetas([p.id for p in publicaciones]),
        )

    @app.route("/colecciones/agregar/<int:id>", methods=["POST"])
    @login_required
    @limiter.limit("60 per hour")
    def agregar_del_catalogo(id):
        prenda = db.session.get(PrendaCatalogo, id)
        destino = request.referrer if request.referrer and _url_segura(request.referrer) else url_for("colecciones")
        if not prenda or not prenda.activa:
            flash("Esa prenda ya no está disponible.", "error")
            return redirect(destino)
        ya = db.session.scalar(
            select(Guardarropa.id).where(Guardarropa.usuario_id == current_user.id, Guardarropa.imagen == prenda.imagen_url)
        )
        if ya:
            flash("Esa prenda ya está en tu guardarropa.", "info")
            return redirect(destino)
        db.session.add(
            Guardarropa(usuario_id=current_user.id, nombre=prenda.nombre, categoria=prenda.categoria,
                       imagen=prenda.imagen_url, origen="coleccion")
        )
        db.session.commit()
        flash(f"«{prenda.nombre}» se agregó a tu guardarropa.", "success")
        return redirect(destino)

    @app.route("/admin")
    @admin_required
    def admin_panel():
        prendas = db.session.scalars(select(PrendaCatalogo).order_by(PrendaCatalogo.created_at.desc(), PrendaCatalogo.id.desc())).all()
        copias = dict(db.session.execute(
            select(Guardarropa.imagen, func.count(Guardarropa.id))
            .where(Guardarropa.imagen.in_([p.imagen_url for p in prendas] or [""]))
            .group_by(Guardarropa.imagen)
        ).all())
        resumen = {
            "total": len(prendas),
            "activas": sum(1 for p in prendas if p.activa),
            "copias": sum(copias.values()),
            "usuarios": db.session.scalar(select(func.count(User.id))),
        }
        reportes = _resumen_reportes()
        resumen["reportadas"] = len(reportes)
        resumen["ocultas"] = sum(1 for r in reportes if r[3])
        return render_template(
            "admin.html", prendas=prendas, copias=copias, resumen=resumen,
            estaciones=ESTACIONES_CATALOGO, categorias=sorted(CATEGORIAS),
        )

    def _resumen_reportes():
        """Publicaciones con al menos un reporte: [(publicacion, total, {motivo: n}, oculta)], más reportadas primero."""
        filas = db.session.execute(
            select(Reporte.publicacion_id, Reporte.motivo, func.count(Reporte.id)).group_by(Reporte.publicacion_id, Reporte.motivo)
        ).all()
        por_pub = {}
        for pid, motivo, n in filas:
            por_pub.setdefault(pid, {})[motivo] = n
        pubs = {p.id: p for p in db.session.scalars(select(Publicacion).where(Publicacion.id.in_(list(por_pub) or [0]))).all()}
        resumen = []
        for pid, motivos in por_pub.items():
            if pid in pubs:
                total = sum(motivos.values())
                resumen.append((pubs[pid], total, motivos, total >= UMBRAL_REPORTES))
        resumen.sort(key=lambda r: (r[1], r[0].id), reverse=True)
        return resumen

    @app.route("/admin/reportes")
    @admin_required
    def admin_reportes():
        return render_template("admin_reportes.html", resumen=_resumen_reportes(), motivos=MOTIVOS_REPORTE)

    @app.route("/admin/reportes/<int:id>/restaurar", methods=["POST"])
    @admin_required
    def admin_restaurar_publicacion(id):
        """Descarta los reportes: la publicación vuelve al feed y las personas pueden reportarla de nuevo."""
        db.session.execute(Reporte.__table__.delete().where(Reporte.publicacion_id == id))
        db.session.commit()
        flash("Reportes descartados: la publicación vuelve a mostrarse.", "success")
        return redirect(url_for("admin_reportes"))

    @app.route("/admin/reportes/<int:id>/eliminar", methods=["POST"])
    @admin_required
    def admin_eliminar_publicacion(id):
        publicacion = db.session.get(Publicacion, id) or abort(404)
        imagen_id = None if publicacion.original_id else publicacion.imagen_id
        db.session.delete(publicacion)  # sus republicaciones, likes y reportes se eliminan en cascada
        db.session.commit()
        if imagen_id:
            eliminar_imagen(imagen_id)
        flash("Publicación eliminada.", "success")
        return redirect(url_for("admin_reportes"))

    @app.route("/admin/prenda", methods=["POST"])
    @admin_required
    @limiter.limit("60 per hour")
    def admin_crear_prenda():
        datos, error = _leer_datos_prenda(request.form)
        archivo = request.files.get("foto")
        if not error and (not archivo or archivo.filename == ""):
            error = "Selecciona la foto de la prenda."
        ext = tipo_imagen(archivo.stream) if not error else None
        if not error and not ext:
            error = "El archivo no es una imagen válida (PNG, JPG o WEBP)."
        if error:
            flash(error, "error")
            return redirect(url_for("admin_panel"))
        try:
            url, imagen_id = subir_imagen(archivo.stream, ext, "catalogo")
        except Exception as e:
            current_app.logger.error(f"Error al subir imagen del catálogo: {e}")
            flash("No pudimos subir la foto. Inténtalo de nuevo.", "error")
            return redirect(url_for("admin_panel"))
        try:
            db.session.add(PrendaCatalogo(imagen_url=url, imagen_id=imagen_id, creado_por=current_user.id, **datos))
            db.session.commit()
            flash("Prenda publicada en colecciones.", "success")
        except Exception:
            db.session.rollback()
            eliminar_imagen(imagen_id)
            flash("No pudimos guardar la prenda.", "error")
        return redirect(url_for("admin_panel"))

    MAX_FOTOS_MASIVO = 20
    MAX_BYTES_FOTO = 5 * 1024 * 1024

    @app.route("/admin/masivo", methods=["GET", "POST"])
    @admin_required
    @limiter.limit("10 per hour", methods=["POST"])
    def admin_subida_masiva():
        """Sube varias prendas de una vez: datos compartidos + nombre, colores, precio y enlace por foto."""
        if request.method == "GET":
            return render_template(
                "admin_masivo.html", estaciones=ESTACIONES_CATALOGO, categorias=sorted(CATEGORIAS), maximo=MAX_FOTOS_MASIVO,
            )
        archivos = [f for f in request.files.getlist("fotos") if f and f.filename]
        if not archivos:
            flash("Selecciona al menos una foto.", "error")
            return redirect(url_for("admin_subida_masiva"))
        if len(archivos) > MAX_FOTOS_MASIVO:
            flash(f"Máximo {MAX_FOTOS_MASIVO} fotos por tanda.", "error")
            return redirect(url_for("admin_subida_masiva"))

        def campo(nombre, i):
            valores = request.form.getlist(nombre)
            return valores[i] if i < len(valores) else ""

        omitidas = set(request.form.getlist("omitir"))
        publicadas, errores = 0, []
        for i, archivo in enumerate(archivos):
            if str(i) in omitidas:
                continue
            etiqueta = f"Foto {i + 1} ({archivo.filename[:40]})"
            datos, error = _leer_datos_prenda({
                "nombre": campo("nombre", i), "colores": campo("colores", i), "precio": campo("precio", i),
                "enlace_compra": campo("enlace_compra", i),
                "categoria": request.form.get("categoria", ""), "estacion": request.form.get("estacion", ""),
                "sucursal": request.form.get("sucursal", ""),
            })
            if error:
                errores.append(f"{etiqueta}: {error}")
                continue
            archivo.stream.seek(0, 2)
            tamano = archivo.stream.tell()
            archivo.stream.seek(0)
            if tamano > MAX_BYTES_FOTO:
                errores.append(f"{etiqueta}: pesa más de 5 MB.")
                continue
            ext = tipo_imagen(archivo.stream)
            if not ext:
                errores.append(f"{etiqueta}: no es una imagen válida (PNG, JPG o WEBP).")
                continue
            try:
                url, imagen_id = subir_imagen(archivo.stream, ext, "catalogo")
            except Exception as e:
                current_app.logger.error(f"Error al subir imagen masiva: {e}")
                errores.append(f"{etiqueta}: no se pudo subir la foto.")
                continue
            try:
                db.session.add(PrendaCatalogo(imagen_url=url, imagen_id=imagen_id, creado_por=current_user.id, **datos))
                db.session.commit()
                publicadas += 1
            except Exception:
                db.session.rollback()
                eliminar_imagen(imagen_id)
                errores.append(f"{etiqueta}: no se pudo guardar.")
        if publicadas:
            flash(f"{publicadas} prenda{'s' if publicadas != 1 else ''} publicada{'s' if publicadas != 1 else ''} en colecciones.", "success")
        for e in errores[:6]:
            flash(e, "error")
        if len(errores) > 6:
            flash(f"Y {len(errores) - 6} errores más.", "error")
        return redirect(url_for("admin_panel") if not errores else url_for("admin_subida_masiva"))

    @app.route("/admin/prenda/<int:id>/editar", methods=["GET", "POST"])
    @admin_required
    def admin_editar_prenda(id):
        prenda = db.session.get(PrendaCatalogo, id) or abort(404)
        if request.method == "GET":
            return render_template("admin_editar.html", p=prenda, estaciones=ESTACIONES_CATALOGO, categorias=sorted(CATEGORIAS))
        datos, error = _leer_datos_prenda(request.form)
        if error:
            flash(error, "error")
            return redirect(url_for("admin_editar_prenda", id=id))
        for campo, valor in datos.items():
            setattr(prenda, campo, valor)
        # Las copias ya agregadas a guardarropas conservan su nombre y foto originales
        db.session.commit()
        flash("Prenda actualizada.", "success")
        return redirect(url_for("admin_panel"))

    @app.route("/admin/prenda/<int:id>/alternar", methods=["POST"])
    @admin_required
    def admin_alternar_prenda(id):
        prenda = db.session.get(PrendaCatalogo, id) or abort(404)
        prenda.activa = not prenda.activa
        db.session.commit()
        flash("Prenda publicada de nuevo." if prenda.activa else "Prenda retirada de colecciones.", "success")
        return redirect(url_for("admin_panel"))

    @app.route("/admin/prenda/<int:id>/eliminar", methods=["POST"])
    @admin_required
    def admin_eliminar_prenda(id):
        prenda = db.session.get(PrendaCatalogo, id) or abort(404)
        url, imagen_id = prenda.imagen_url, prenda.imagen_id
        db.session.delete(prenda)
        db.session.commit()
        if not _imagen_en_uso(url):  # si alguien ya la copió, la foto se conserva
            eliminar_imagen(imagen_id)
        flash("Prenda eliminada de colecciones.", "success")
        return redirect(url_for("admin_panel"))

    # ---------- COMUNIDAD (RED SOCIAL DE ESTILO) ----------
    def _ids_ocultos():
        """Publicaciones con reportes de al menos UMBRAL_REPORTES personas distintas."""
        return (
            select(Reporte.publicacion_id)
            .group_by(Reporte.publicacion_id)
            .having(func.count(Reporte.usuario_id) >= UMBRAL_REPORTES)
        )

    def _contactos(limite=15):
        """Personas con las que ya hay una conversación, las más recientes primero."""
        yo = current_user.id
        otro = case((Mensaje.remitente_id == yo, Mensaje.destinatario_id), else_=Mensaje.remitente_id)
        filas = db.session.execute(
            select(otro, func.max(Mensaje.id))
            .where(or_(Mensaje.remitente_id == yo, Mensaje.destinatario_id == yo))
            .group_by(otro)
            .order_by(func.max(Mensaje.id).desc())
            .limit(limite)
        ).all()
        ids = [f[0] for f in filas]
        if not ids:
            return []
        nombres = dict(db.session.execute(select(User.id, User.nombre).where(User.id.in_(ids))).all())
        return [(i, nombres[i]) for i in ids if i in nombres]

    def _puede_ver_publicacion(p):
        if p is None:
            return False
        if current_user.is_authenticated and current_user.id == p.usuario_id:
            return True
        ocultas = set(db.session.scalars(_ids_ocultos()))
        return p.id not in ocultas and not (p.original_id and p.original_id in ocultas)

    def _original_visible():
        """Una republicación se oculta junto con su original reportada."""
        return Publicacion.original_id.is_(None) | Publicacion.original_id.not_in(_ids_ocultos())

    def _contexto_tarjetas(ids):
        """Likes, reportes y estado de revisión necesarios para dibujar tarjetas de publicación."""
        likes_por_pub, mis_likes, mis_reportes, en_revision = {}, set(), set(), set()
        mis_republicadas = set()
        if ids:
            likes_por_pub = dict(
                db.session.execute(
                    select(Like.publicacion_id, func.count(Like.id))
                    .where(Like.publicacion_id.in_(ids))
                    .group_by(Like.publicacion_id)
                ).all()
            )
            en_revision = set(
                db.session.scalars(select(Reporte.publicacion_id).where(Reporte.publicacion_id.in_(ids))
                                   .group_by(Reporte.publicacion_id)
                                   .having(func.count(Reporte.usuario_id) >= UMBRAL_REPORTES)).all()
            )
            if current_user.is_authenticated:
                mis_likes = set(db.session.scalars(
                    select(Like.publicacion_id).where(
                        Like.usuario_id == current_user.id, Like.publicacion_id.in_(ids))).all())
                mis_reportes = set(db.session.scalars(
                    select(Reporte.publicacion_id).where(
                        Reporte.usuario_id == current_user.id, Reporte.publicacion_id.in_(ids))).all())
                mis_republicadas = set(db.session.scalars(
                    select(Publicacion.original_id).where(
                        Publicacion.usuario_id == current_user.id, Publicacion.original_id.in_(ids))).all())
        contactos = _contactos() if current_user.is_authenticated else []
        return {
            "contactos": contactos,
            "likes_por_pub": likes_por_pub,
            "mis_likes": mis_likes,
            "mis_reportes": mis_reportes,
            "en_revision": en_revision,
            "mis_republicadas": mis_republicadas,
            "motivos": MOTIVOS_REPORTE,
        }

    @app.route("/comunidad")
    def comunidad():
        pagina = request.args.get("pagina", 1, type=int)
        # Las publicaciones ocultas por reportes solo las ve su autora o autor
        consulta = _visibles_en_comunidad(select(Publicacion))
        publicaciones = db.paginate(
            consulta.order_by(Publicacion.created_at.desc(), Publicacion.id.desc()),
            page=pagina,
            per_page=9,
            error_out=False,
        )

        ultimo_resultado = current_user.resultados.first() if current_user.is_authenticated else None
        return render_template(
            "comunidad.html",
            publicaciones=publicaciones,
            ultimo_resultado=ultimo_resultado,
            **_contexto_tarjetas([p.id for p in publicaciones.items]),
        )

    @app.route("/comunidad/publicar", methods=["POST"])
    @login_required
    @limiter.limit("10 per hour")
    def publicar_outfit():
        ultimo = current_user.resultados.first()
        if not ultimo:
            flash("Haz primero el test de colorimetría para poder publicar tu outfit.", "info")
            return redirect(url_for("test"))

        archivo = request.files.get("foto")
        descripcion = request.form.get("descripcion", "").strip()[:MAX_DESCRIPCION]

        if not archivo or archivo.filename == "":
            flash("Selecciona la foto de tu outfit.", "error")
            return redirect(url_for("comunidad"))

        ext = tipo_imagen(archivo.stream)
        if not ext:
            flash("El archivo no es una imagen válida (PNG, JPG o WEBP).", "error")
            return redirect(url_for("comunidad"))

        try:
            url, imagen_id = subir_imagen(archivo.stream, ext, "comunidad")
        except Exception as e:
            current_app.logger.error(f"Error al subir imagen de comunidad: {e}")
            flash("No pudimos subir tu foto. Inténtalo de nuevo en un momento.", "error")
            return redirect(url_for("comunidad"))

        try:
            db.session.add(
                Publicacion(
                    usuario_id=current_user.id,
                    imagen_url=url,
                    imagen_id=imagen_id,
                    descripcion=descripcion or None,
                    estacion=ultimo.estacion,
                    subtono=ultimo.subtono,
                    paleta=paleta_de_estacion(ultimo.estacion),
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            eliminar_imagen(imagen_id)
            flash("No pudimos guardar tu publicación. Inténtalo de nuevo.", "error")
            return redirect(url_for("comunidad"))

        flash("¡Tu outfit ya está en la comunidad!", "success")
        return redirect(url_for("comunidad"))

    @app.route("/comunidad/eliminar/<int:id>", methods=["POST"])
    @login_required
    def eliminar_publicacion(id):
        publicacion = db.session.scalar(select(Publicacion).filter_by(id=id, usuario_id=current_user.id))
        if not publicacion:
            flash("Publicación no encontrada.", "error")
            return redirect(url_for("comunidad"))

        # Una republicación comparte la foto del original: no se borra de Cloudinary.
        # Si se elimina un original, sus republicaciones también (cascada), así que la foto sobra.
        imagen_id = None if publicacion.original_id else publicacion.imagen_id
        db.session.delete(publicacion)
        db.session.commit()
        if imagen_id:
            eliminar_imagen(imagen_id)
        flash("Publicación eliminada.", "success")
        return redirect(url_for("comunidad"))

    @app.route("/comunidad/republicar/<int:id>", methods=["POST"])
    @login_required
    @limiter.limit("30 per hour")
    def republicar(id):
        publicacion = db.session.get(Publicacion, id)
        if publicacion and publicacion.original_id:
            publicacion = publicacion.original  # siempre se republica la publicación de origen
        if not publicacion or publicacion.id in set(db.session.scalars(_ids_ocultos())):
            flash("Publicación no encontrada.", "error")
            return redirect(url_for("comunidad"))
        if publicacion.usuario_id == current_user.id:
            flash("Esa publicación ya es tuya.", "info")
            return redirect(url_for("comunidad"))
        ya = db.session.scalar(
            select(Publicacion.id).where(
                Publicacion.usuario_id == current_user.id, Publicacion.original_id == publicacion.id
            )
        )
        if ya:
            flash("Ya republicaste este outfit.", "info")
            return redirect(url_for("comunidad"))

        comentario = request.form.get("descripcion", "").strip()[:MAX_DESCRIPCION]
        db.session.add(
            Publicacion(
                usuario_id=current_user.id,
                imagen_url=publicacion.imagen_url,
                imagen_id=publicacion.imagen_id,
                descripcion=comentario or None,
                estacion=publicacion.estacion,
                subtono=publicacion.subtono,
                paleta=publicacion.paleta,
                original_id=publicacion.id,
            )
        )
        db.session.commit()
        flash("¡Republicaste el outfit en tu perfil de la comunidad!", "success")
        return redirect(url_for("comunidad"))

    @app.route("/p/<int:id>")
    def ver_publicacion(id):
        """Página pública de una publicación, pensada para compartir por enlace."""
        p = db.session.get(Publicacion, id)
        oculta = p is not None and (
            p.id in set(db.session.scalars(_ids_ocultos()))
            or (p.original_id and p.original_id in set(db.session.scalars(_ids_ocultos())))
        )
        es_autor = p is not None and current_user.is_authenticated and current_user.id == p.usuario_id
        if p is None or (oculta and not es_autor):
            return render_template("publicacion.html", p=None), 404
        return render_template("publicacion.html", p=p, **_contexto_tarjetas([p.id]))

    # ---------- MENSAJES PRIVADOS ----------
    _escribiendo = {}  # {(remitente_id, destinatario_id): timestamp}

    def _puede_modificar_mensaje(msg):
        if not msg or not msg.created_at:
            return False
        creado = msg.created_at
        ahora = datetime.now(timezone.utc) if creado.tzinfo is not None else datetime.utcnow()
        return (ahora - creado).total_seconds() <= LIMITE_EDICION_SEGUNDOS

    @app.context_processor
    def contador_mensajes():
        if request.endpoint == "static" or not current_user.is_authenticated:
            return {"mensajes_sin_leer": 0}
        total = db.session.scalar(
            select(func.count(Mensaje.id)).where(
                Mensaje.destinatario_id == current_user.id, Mensaje.leido.is_(False)
            )
        )
        return {"mensajes_sin_leer": total or 0}

    def _publicacion_adjunta(valor):
        """Devuelve la publicación indicada si existe y la persona puede verla."""
        try:
            pub = db.session.get(Publicacion, int(valor)) if valor else None
        except (TypeError, ValueError):
            return None
        return pub if _puede_ver_publicacion(pub) else None

    @app.route("/mensajes")
    @login_required
    def bandeja():
        yo = current_user.id
        otro = case((Mensaje.remitente_id == yo, Mensaje.destinatario_id), else_=Mensaje.remitente_id)
        ultimos = (
            select(func.max(Mensaje.id))
            .where(or_(Mensaje.remitente_id == yo, Mensaje.destinatario_id == yo))
            .group_by(otro)
        )
        ultimos_msgs = db.session.scalars(
            select(Mensaje).where(Mensaje.id.in_(ultimos)).order_by(Mensaje.id.desc()).limit(50)
        ).all()
        sin_leer = dict(
            db.session.execute(
                select(Mensaje.remitente_id, func.count(Mensaje.id))
                .where(Mensaje.destinatario_id == yo, Mensaje.leido.is_(False))
                .group_by(Mensaje.remitente_id)
            ).all()
        )
        conversaciones = [
            {
                "persona": m.destinatario if m.remitente_id == yo else m.remitente,
                "ultimo": m,
                "sin_leer": sin_leer.get(m.remitente_id, 0) if m.remitente_id != yo else 0,
            }
            for m in ultimos_msgs
        ]
        return render_template("mensajes.html", conversaciones=conversaciones)

    @app.route("/mensajes/nuevo")
    @login_required
    def mensajes_nuevo():
        q = request.args.get("q", "").strip()[:60]
        publicacion = _publicacion_adjunta(request.args.get("publicacion"))
        personas = []
        if len(q) >= 2:
            patron = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            personas = db.session.scalars(
                select(User)
                .where(User.nombre.ilike(patron, escape="\\"), User.id != current_user.id, User.is_confirmed.is_(True))
                .order_by(User.nombre)
                .limit(10)
            ).all()
        return render_template("mensajes_nuevo.html", q=q, personas=personas, publicacion=publicacion)

    @app.route("/mensajes/<int:uid>", methods=["GET", "POST"])
    @login_required
    @limiter.limit("120 per hour", methods=["POST"])
    def conversacion(uid):
        persona = db.session.get(User, uid)
        if not persona or not persona.is_confirmed:
            flash("Persona no encontrada.", "error")
            return redirect(url_for("bandeja"))
        if persona.id == current_user.id:
            flash("No puedes enviarte mensajes a ti mismo.", "info")
            return redirect(url_for("bandeja"))
        yo = current_user.id

        if request.method == "POST":
            texto = request.form.get("texto", "").strip()[:MAX_MENSAJE]
            publicacion = _publicacion_adjunta(request.form.get("publicacion_id"))
            if not texto and not publicacion:
                flash("Escribe un mensaje antes de enviarlo.", "error")
                return redirect(url_for("conversacion", uid=uid))
            db.session.add(
                Mensaje(
                    remitente_id=yo,
                    destinatario_id=uid,
                    texto=texto or None,
                    publicacion_id=publicacion.id if publicacion else None,
                )
            )
            db.session.commit()
            _escribiendo.pop((yo, uid), None)
            return redirect(url_for("conversacion", uid=uid) + "#final")

        pendientes = db.session.scalars(
            select(Mensaje).where(
                Mensaje.remitente_id == uid, Mensaje.destinatario_id == yo, Mensaje.leido.is_(False)
            )
        ).all()
        for m in pendientes:
            m.leido = True
        if pendientes:
            db.session.commit()

        mensajes = db.session.scalars(
            select(Mensaje)
            .where(
                or_(
                    (Mensaje.remitente_id == yo) & (Mensaje.destinatario_id == uid),
                    (Mensaje.remitente_id == uid) & (Mensaje.destinatario_id == yo),
                )
            )
            .order_by(Mensaje.id.desc())
            .limit(100)
        ).all()[::-1]
        adjunta = _publicacion_adjunta(request.args.get("publicacion"))
        return render_template(
            "conversacion.html", persona=persona, mensajes=mensajes, adjunta=adjunta,
            puede_ver=_puede_ver_publicacion, puede_modificar=_puede_modificar_mensaje,
        )

    @app.route("/api/mensajes/<int:uid>/typing", methods=["POST"])
    @login_required
    @limiter.exempt
    def api_mensajes_typing(uid):
        _escribiendo[(current_user.id, uid)] = time.time()
        return jsonify({"ok": True})

    @app.route("/api/mensajes/editar/<int:mid>", methods=["POST"])
    @login_required
    @limiter.exempt
    def api_editar_mensaje(mid):
        msg = db.session.get(Mensaje, mid)
        if not msg or msg.remitente_id != current_user.id:
            return jsonify({"error": "No autorizado"}), 403
        if not _puede_modificar_mensaje(msg):
            return jsonify({"error": "El tiempo límite para editar este mensaje ha expirado"}), 403
        data = request.get_json(silent=True) or {}
        texto = str(data.get("texto", "")).strip()[:MAX_MENSAJE]
        if not texto:
            return jsonify({"error": "El mensaje no puede estar vacío"}), 400
        msg.texto = texto
        db.session.commit()
        return jsonify({"ok": True, "texto": msg.texto})

    @app.route("/api/mensajes/eliminar/<int:mid>", methods=["POST"])
    @login_required
    @limiter.exempt
    def api_eliminar_mensaje(mid):
        msg = db.session.get(Mensaje, mid)
        if not msg or msg.remitente_id != current_user.id:
            return jsonify({"error": "No autorizado"}), 403
        if not _puede_modificar_mensaje(msg):
            return jsonify({"error": "El tiempo límite para eliminar este mensaje ha expirado"}), 403
        db.session.delete(msg)
        db.session.commit()
        return jsonify({"ok": True})

    @app.route("/api/mensajes/<int:uid>/estado")
    @login_required
    @limiter.exempt
    def api_mensajes_estado(uid):
        yo = current_user.id

        todos = db.session.scalars(
            select(Mensaje)
            .where(
                or_(
                    (Mensaje.remitente_id == yo) & (Mensaje.destinatario_id == uid),
                    (Mensaje.remitente_id == uid) & (Mensaje.destinatario_id == yo),
                )
            )
            .order_by(Mensaje.id.desc())
            .limit(100)
        ).all()[::-1]

        hubo_leidos = False
        for m in todos:
            if m.destinatario_id == yo and not m.leido:
                m.leido = True
                hubo_leidos = True
        if hubo_leidos:
            db.session.commit()

        esta_escribiendo = (time.time() - _escribiendo.get((uid, yo), 0)) < 3.5

        return jsonify({
            "escribiendo": esta_escribiendo,
            "mensajes": [
                {
                    "id": m.id,
                    "mio": m.remitente_id == yo,
                    "editable": (m.remitente_id == yo) and _puede_modificar_mensaje(m),
                    "texto": m.texto or "",
                    "leido": bool(m.leido),
                    "fecha": m.created_at.strftime("%d/%m %H:%M") if m.created_at else "",
                }
                for m in todos
            ],
        })

    @app.route("/comunidad/like/<int:id>", methods=["POST"])
    @login_required
    @limiter.limit("120 per hour")
    def toggle_like(id):
        publicacion = db.session.get(Publicacion, id)
        if not publicacion:
            return jsonify({"error": "Publicación no encontrada"}), 404

        existente = db.session.scalar(select(Like).filter_by(publicacion_id=id, usuario_id=current_user.id))
        if existente:
            db.session.delete(existente)
            le_gusta = False
        else:
            db.session.add(Like(publicacion_id=id, usuario_id=current_user.id))
            le_gusta = True
        try:
            db.session.commit()
        except IntegrityError:  # doble clic simultáneo: el like ya existía
            db.session.rollback()
            le_gusta = True

        total = db.session.scalar(select(func.count(Like.id)).where(Like.publicacion_id == id))
        return jsonify({"liked": le_gusta, "total": total})

    @app.route("/comunidad/reportar/<int:id>", methods=["POST"])
    @login_required
    @limiter.limit("20 per hour")
    def reportar_publicacion(id):
        publicacion = db.session.get(Publicacion, id)
        motivo = request.form.get("motivo", "")
        if not publicacion:
            flash("Publicación no encontrada.", "error")
        elif publicacion.usuario_id == current_user.id:
            flash("No puedes reportar tu propia publicación.", "error")
        elif motivo not in MOTIVOS_REPORTE:
            flash("Elige un motivo para el reporte.", "error")
        else:
            try:
                db.session.add(Reporte(publicacion_id=id, usuario_id=current_user.id, motivo=motivo))
                db.session.commit()
                flash("Gracias, recibimos tu reporte.", "success")
            except IntegrityError:
                db.session.rollback()
                flash("Ya habías reportado esta publicación.", "info")
        return redirect(request.referrer if request.referrer and _url_segura(request.referrer) else url_for("comunidad"))