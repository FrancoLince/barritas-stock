from datetime import datetime, timedelta, timezone
from calendar import monthrange
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import os
import json
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from sqlalchemy.orm import joinedload, selectinload
from database import db, init_db
from models import (
    TipoCliente, Producto, PrecioProducto, Compra, DetalleCompra, 
    Cliente, Venta, DetalleVenta, User, Caja, MovimientoCaja, Cuota, PagoCuota, PagoVenta
)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev_key_super_secreta")
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=30)

init_db(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"
login_manager.login_message = "Por favor, inicia sesión para acceder."

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# ---------------------------------------------------------
# ENDPOINT DE SALUD / MONITOREO DE SERVIDOR
# ---------------------------------------------------------
@app.route('/health')
def health():
    try:
        db.session.execute(db.text('SELECT 1'))
        return jsonify({'status': 'ok', 'database': 'connected'}), 200
    except Exception as e:
        return jsonify({'status': 'error', 'reason': str(e)}), 500


# --- FUNCIONES AUXILIARES DE CAJA ---
def obtener_o_crear_caja():
    try:
        caja = db.session.get(Caja, 1) or Caja.query.first()
        if not caja:
            caja = Caja(id=1, saldo_efectivo=0.0, saldo_transferencia=0.0)
            db.session.add(caja)
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        caja = Caja.query.first()
        if not caja:
            caja = Caja(id=1, saldo_efectivo=0.0, saldo_transferencia=0.0)
            db.session.add(caja)
            db.session.commit()

    if caja.saldo_efectivo is None:
        caja.saldo_efectivo = 0.0
    if caja.saldo_transferencia is None:
        caja.saldo_transferencia = 0.0

    return caja


def registrar_movimiento_caja(tipo, medio, monto, concepto):
    """Registra una transacción en el historial de auditoría de caja."""
    if monto and float(monto) > 0:
        mov = MovimientoCaja(
            tipo=tipo,
            medio=medio,
            monto=float(monto),
            concepto=concepto
        )
        db.session.add(mov)


def opciones_venta_listado():
    return (
        joinedload(Venta.cliente),
        selectinload(Venta.detalles).joinedload(DetalleVenta.producto),
        selectinload(Venta.cuotas).selectinload(Cuota.pagos),
        selectinload(Venta.pagos_parciales),
    )


def crear_plan_cuotas(venta, cantidad):
    total_centavos = int(
        (Decimal(str(venta.total)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) * 100
    )
    if cantidad > total_centavos:
        raise ValueError("La cantidad de cuotas no puede superar los centavos del total de la venta.")

    monto_base, resto = divmod(total_centavos, cantidad)
    fecha_base = venta.fecha.date() if venta.fecha else datetime.now().date()

    for indice in range(cantidad):
        mes_indice = fecha_base.month - 1 + indice + 1
        anio = fecha_base.year + mes_indice // 12
        mes = mes_indice % 12 + 1
        dia = min(fecha_base.day, monthrange(anio, mes)[1])
        monto_centavos = monto_base + (1 if indice < resto else 0)
        db.session.add(Cuota(
            venta_id=venta.id,
            numero=indice + 1,
            fecha_vencimiento=datetime(anio, mes, dia).date(),
            monto=Decimal(monto_centavos) / 100
        ))


# --- INICIALIZACIÓN DE DATOS (SEED) ---
with app.app_context():
    try:
        tipos_defecto = ['Mayorista', 'Revendedor', 'Minorista', 'Distribuidoras grandes']
        for nombre in tipos_defecto:
            if not TipoCliente.query.filter_by(nombre=nombre).first():
                db.session.add(TipoCliente(nombre=nombre))
        
        usuarios_iniciales = [
            ("admin", "admin"),
            ("Emilia", "Barritas123"),
            ("Analia", "Barritas123"),
            ("Cati", "Barritas123")
        ]

        for username, password in usuarios_iniciales:
            usuario = User.query.filter_by(username=username).first()
            if not usuario:
                nuevo_usuario = User(username=username)
                nuevo_usuario.set_password(password)
                db.session.add(nuevo_usuario)
            
        db.session.commit()
    except Exception as e:
        db.session.rollback()


# ---------------------------------------------------------
# RUTAS DE AUTENTICACIÓN
# ---------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("index"))
        
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        user = User.query.filter_by(username=username).first()
        
        if user and user.check_password(password):
            login_user(user, remember=False) 
            return redirect(url_for("index"))
        else:
            flash("Usuario o contraseña incorrectos", "error")
            
    return render_template("login.html")

@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


# ---------------------------------------------------------
# DASHBOARD PRINCIPAL
# ---------------------------------------------------------

@app.route('/')
@login_required
def index():
    productos = Producto.query.all()
    clientes_list = Cliente.query.all()
    ventas_list = Venta.query.options(
        selectinload(Venta.detalles),
        selectinload(Venta.cuotas).selectinload(Cuota.pagos),
        selectinload(Venta.pagos_parciales)
    ).all()

    ventas_cobradas = [
        v for v in ventas_list 
        if v.observaciones and (
            any(estado in v.observaciones for estado in ['Efectivo', 'Transferencia', 'Mixto'])
            or (v.observaciones == 'Cuotas' and v.saldo_cuotas == 0)
            or (v.observaciones == 'Pagos parciales' and v.saldo_pendiente == 0)
        )
    ]

    total_cajas_stock = sum(p.stock_cajas for p in productos)
    total_ventas_dinero = sum(float(v.total or 0) for v in ventas_cobradas)
    total_costos = sum(float(v.costo_total or 0) for v in ventas_cobradas)
    total_ganancias = sum(float(v.ganancia or 0) for v in ventas_cobradas)
    
    total_cajas_vendidas = sum(
        sum(d.cantidad_cajas for d in v.detalles) if v.detalles else 0
        for v in ventas_list
    )

    alertas_stock = [p for p in productos if p.stock_cajas <= p.stock_minimo]

    return render_template(
        'dashboard.html',
        total_cajas_stock=total_cajas_stock,
        total_ventas_dinero=total_ventas_dinero,
        total_costos=total_costos,
        total_ganancias=total_ganancias,
        cant_clientes=len(clientes_list),
        total_cajas_vendidas=total_cajas_vendidas,
        alertas_stock=alertas_stock
    )


# ---------------------------------------------------------
# GESTIÓN DE CAJA Y CAPITAL
# ---------------------------------------------------------

@app.route('/caja', methods=['GET', 'POST'])
@login_required
def caja():
    caja_obj = obtener_o_crear_caja()

    if request.method == 'POST':
        try:
            nuevo_ef = float(request.form.get('saldo_efectivo', 0.0) or 0.0)
            nuevo_tr = float(request.form.get('saldo_transferencia', 0.0) or 0.0)

            diff_ef = nuevo_ef - float(caja_obj.saldo_efectivo or 0)
            diff_tr = nuevo_tr - float(caja_obj.saldo_transferencia or 0)

            if diff_ef != 0:
                tipo = 'Ingreso' if diff_ef > 0 else 'Egreso'
                registrar_movimiento_caja(tipo, 'Efectivo', abs(diff_ef), 'Ajuste Manual Absoluto')

            if diff_tr != 0:
                tipo = 'Ingreso' if diff_tr > 0 else 'Egreso'
                registrar_movimiento_caja(tipo, 'Transferencia', abs(diff_tr), 'Ajuste Manual Absoluto')

            caja_obj.saldo_efectivo = nuevo_ef
            caja_obj.saldo_transferencia = nuevo_tr
            db.session.commit()
            flash("Saldos de caja actualizados correctamente.", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Error al actualizar la caja: {str(e)}", "danger")
        return redirect(url_for('caja'))

    movimientos = MovimientoCaja.query.order_by(MovimientoCaja.fecha.desc()).limit(50).all()
    return render_template('caja.html', caja=caja_obj, movimientos=movimientos)


@app.route('/caja/movimiento', methods=['POST'])
@login_required
def movimiento_caja():
    tipo_movimiento = request.form.get('tipo_movimiento')
    medio = request.form.get('medio')
    try:
        monto = float(request.form.get('monto', 0.0) or 0.0)
    except (TypeError, ValueError):
        flash("El monto debe ser un número mayor a 0.", "warning")
        return redirect(url_for('caja'))

    concepto_input = request.form.get('concepto', '').strip()

    if not math.isfinite(monto) or monto <= 0:
        flash("El monto debe ser mayor a 0.", "warning")
        return redirect(url_for('caja'))

    caja_obj = obtener_o_crear_caja()
    medio_str = 'Efectivo' if medio == 'efectivo' else 'Transferencia'

    if tipo_movimiento == 'sumar':
        if medio == 'efectivo':
            caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + monto
        elif medio == 'transferencia':
            caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + monto
        
        concepto = concepto_input if concepto_input else 'Ingreso de Caja'
        registrar_movimiento_caja('Ingreso', medio_str, monto, concepto)
        flash(f"Se sumaron ${monto:,.2f} al saldo de {medio_str}.", "success")

    elif tipo_movimiento == 'restar':
        if medio == 'efectivo':
            caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - monto
        elif medio == 'transferencia':
            caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - monto
        
        concepto = concepto_input if concepto_input else 'Egreso de Caja'
        registrar_movimiento_caja('Egreso', medio_str, monto, concepto)
        flash(f"Se restaron ${monto:,.2f} del saldo de {medio_str}.", "warning")

    db.session.commit()
    return redirect(url_for('caja'))


# ---------------------------------------------------------
# GESTIÓN DE PRODUCTOS Y PRECIOS
# ---------------------------------------------------------

@app.route('/productos', methods=['GET', 'POST'])
@login_required
def productos():
    if request.method == 'POST':
        nombre = request.form.get('nombre')
        marca = request.form.get('marca')
        sabor = request.form.get('sabor')
        contenido_caja = int(request.form.get('contenido_caja', 12) or 12)

        stk_raw = request.form.get('stock_cajas')
        stock_cajas = int(stk_raw) if stk_raw and stk_raw.strip() != "" else 0

        stk_min_raw = request.form.get('stock_minimo')
        stock_minimo = int(stk_min_raw) if stk_min_raw and stk_min_raw.strip() != "" else 0

        costo_raw = request.form.get('costo_caja')
        costo_caja = float(costo_raw) if costo_raw and costo_raw.strip() != "" else 0.0

        nuevo_prod = Producto(
            nombre=nombre,
            marca=marca,
            sabor=sabor,
            contenido_caja=contenido_caja,
            stock_cajas=stock_cajas,
            stock_minimo=stock_minimo,
            costo_caja=costo_caja
        )
        db.session.add(nuevo_prod)
        db.session.flush()

        tipos = TipoCliente.query.all()
        for t in tipos:
            precio_val = request.form.get(f'precio_tipo_{t.id}')
            if precio_val and precio_val.strip() != "":
                p_prod = PrecioProducto(
                    producto_id=nuevo_prod.id,
                    tipo_cliente_id=t.id,
                    precio_caja=float(precio_val)
                )
                db.session.add(p_prod)
        
        db.session.commit()
        flash("Producto registrado con éxito.", "success")
        return redirect(url_for('productos'))

    prods = Producto.query.options(selectinload(Producto.precios)).all()
    tipos = TipoCliente.query.all()
    return render_template('productos.html', productos=prods, tipos_cliente=tipos)


@app.route('/productos/<int:producto_id>/ajustar-stock', methods=['POST'])
@login_required
def ajustar_stock(producto_id):
    nuevo_stock = int(request.form.get('nuevo_stock', 0) or 0)
    prod = db.session.get(Producto, producto_id) or db.first_or_404(Producto, producto_id)
    if nuevo_stock >= 0:
        prod.stock_cajas = nuevo_stock
        db.session.commit()
        flash("Stock ajustado correctamente.", "success")
    return redirect(url_for('stock'))


@app.route('/productos/<int:producto_id>/editar', methods=['GET', 'POST'])
@login_required
def editar_producto(producto_id):
    prod = db.session.get(Producto, producto_id) or db.first_or_404(Producto, producto_id)
    tipos = TipoCliente.query.all()

    if request.method == 'POST':
        prod.nombre = request.form.get('nombre')
        prod.marca = request.form.get('marca')
        prod.sabor = request.form.get('sabor')
        prod.contenido_caja = int(request.form.get('contenido_caja', 12) or 12)
        
        stk_raw = request.form.get('stock_cajas')
        prod.stock_cajas = int(stk_raw) if stk_raw and stk_raw.strip() != "" else 0

        stk_min_raw = request.form.get('stock_minimo')
        prod.stock_minimo = int(stk_min_raw) if stk_min_raw and stk_min_raw.strip() != "" else 0

        costo_raw = request.form.get('costo_caja')
        prod.costo_caja = float(costo_raw) if costo_raw and costo_raw.strip() != "" else 0.0

        for t in tipos:
            precio_val = request.form.get(f'precio_tipo_{t.id}')
            if precio_val and precio_val.strip() != "":
                precio_obj = PrecioProducto.query.filter_by(
                    producto_id=prod.id, 
                    tipo_cliente_id=t.id
                ).first()

                if precio_obj:
                    precio_obj.precio_caja = float(precio_val)
                else:
                    nuevo_precio = PrecioProducto(
                        producto_id=prod.id,
                        tipo_cliente_id=t.id,
                        precio_caja=float(precio_val)
                    )
                    db.session.add(nuevo_precio)

        db.session.commit()
        flash("Producto actualizado correctamente.", "success")
        return redirect(url_for('productos'))

    precios_map = {p.tipo_cliente_id: float(p.precio_caja) for p in prod.precios}
    return render_template('editar_producto.html', producto=prod, tipos_cliente=tipos, precios_map=precios_map)


@app.route('/productos/<int:producto_id>/eliminar', methods=['POST'])
@login_required
def eliminar_producto(producto_id):
    prod = db.session.get(Producto, producto_id) or db.first_or_404(Producto, producto_id)
    db.session.delete(prod)
    db.session.commit()
    flash("Producto eliminado correctamente.", "info")
    return redirect(url_for('productos'))


# ---------------------------------------------------------
# CONTROL DE STOCK
# ---------------------------------------------------------

@app.route('/stock')
@login_required
def stock():
    prods = Producto.query.options(selectinload(Producto.precios).joinedload(PrecioProducto.tipo_rel)).all()
    tipos = TipoCliente.query.all()
    
    matriz_precios = {}
    for p in prods:
        matriz_precios[p.id] = {}
        for precio_obj in p.precios:
            if precio_obj.tipo_rel:
                matriz_precios[p.id][precio_obj.tipo_rel.nombre] = float(precio_obj.precio_caja)

    return render_template('stock.html', productos=prods, tipos_cliente=tipos, precios=matriz_precios)


# ---------------------------------------------------------
# INGRESO Y EDICIÓN DE COMPRAS
# ---------------------------------------------------------

@app.route('/compras', methods=['GET', 'POST'])
@login_required
def compras():
    if request.method == 'POST':
        carrito_json = request.form.get('carrito_data', '')
        
        items_compra = []
        if carrito_json:
            try:
                items_compra = json.loads(carrito_json)
            except json.JSONDecodeError:
                items_compra = []

        if not items_compra:
            prod_id_raw = request.form.get('producto_id')
            cant_raw = request.form.get('cantidad_cajas')
            costo_raw = request.form.get('costo_por_caja')

            if prod_id_raw and cant_raw and costo_raw:
                items_compra.append({
                    'producto_id': int(prod_id_raw),
                    'cantidad_cajas': int(cant_raw),
                    'costo_por_caja': float(costo_raw)
                })

        if not items_compra:
            flash("Por favor completa todos los campos requeridos (Producto, Cantidad y Costo) o agrega ítems al carrito.", "danger")
            return redirect(url_for('compras'))

        proveedor = request.form.get('proveedor', '')
        medio_pago = request.form.get('medio_pago', 'Efectivo')

        costo_total = 0.0
        for item in items_compra:
            cant = int(item.get('cantidad_cajas') or item.get('cantidad', 0))
            costo = float(item.get('costo_por_caja') or item.get('costo_unitario', 0))
            costo_total += (cant * costo)

        monto_efectivo = 0.0
        monto_transferencia = 0.0
        caja_obj = obtener_o_crear_caja()

        nueva_compra = Compra(
            proveedor=proveedor,
            medio_pago=medio_pago,
            costo_total=costo_total,
            monto_efectivo=0.0,
            monto_transferencia=0.0
        )
        db.session.add(nueva_compra)
        db.session.flush()

        if medio_pago == 'Transferencia':
            monto_transferencia = costo_total
            caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - costo_total
            registrar_movimiento_caja('Egreso', 'Transferencia', costo_total, f'Compra #{nueva_compra.id}')
        elif medio_pago == 'Efectivo':
            monto_efectivo = costo_total
            caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - costo_total
            registrar_movimiento_caja('Egreso', 'Efectivo', costo_total, f'Compra #{nueva_compra.id}')
        elif medio_pago == 'Mixto':
            monto_efectivo = float(request.form.get('monto_efectivo') or 0.0)
            monto_transferencia = float(request.form.get('monto_transferencia') or 0.0)

            if abs((monto_efectivo + monto_transferencia) - costo_total) > 0.01:
                db.session.rollback()
                flash("Error: La suma de efectivo y transferencia no coincide con el costo total de la compra.", "danger")
                return redirect(url_for('compras'))

            caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - monto_efectivo
            caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - monto_transferencia

            if monto_efectivo > 0:
                registrar_movimiento_caja('Egreso', 'Efectivo', monto_efectivo, f'Compra #{nueva_compra.id}')
            if monto_transferencia > 0:
                registrar_movimiento_caja('Egreso', 'Transferencia', monto_transferencia, f'Compra #{nueva_compra.id}')
        else:
            # Para 'Debiendo' y 'Pendiente' NO se descuenta dinero de caja
            monto_efectivo = 0.0
            monto_transferencia = 0.0

        nueva_compra.monto_efectivo = monto_efectivo
        nueva_compra.monto_transferencia = monto_transferencia

        for item in items_compra:
            p_id = int(item.get('producto_id'))
            cant = int(item.get('cantidad_cajas') or item.get('cantidad', 0))
            costo = float(item.get('costo_por_caja') or item.get('costo_unitario', 0))

            prod = db.session.get(Producto, p_id)
            if prod:
                prod.stock_cajas += cant
                prod.costo_caja = costo

                detalle = DetalleCompra(
                    compra_id=nueva_compra.id,
                    producto_id=prod.id,
                    cantidad_cajas=cant,
                    costo_por_caja=costo,
                    subtotal=cant * costo
                )
                db.session.add(detalle)

        db.session.commit()
        flash("Compra registrada correctamente.", "success")
        return redirect(url_for('compras'))

    lista_compras = Compra.query.options(
        selectinload(Compra.detalles).joinedload(DetalleCompra.producto)
    ).order_by(Compra.fecha.desc()).all()

    prods = Producto.query.all()
    return render_template('compras.html', compras=lista_compras, productos=prods)


@app.route('/compras/<int:compra_id>/editar', methods=['GET', 'POST'])
@login_required
def editar_compra(compra_id):
    compra = db.session.get(Compra, compra_id) or db.first_or_404(Compra, compra_id)

    if request.method == 'POST':
        try:
            caja_obj = obtener_o_crear_caja()

            # Revertir el saldo previo en caja si provenía de un pago inmediato
            if compra.medio_pago == 'Mixto':
                ef_prev = float(compra.monto_efectivo or 0)
                tr_prev = float(compra.monto_transferencia or 0)
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + ef_prev
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + tr_prev
            elif compra.medio_pago == 'Transferencia':
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + float(compra.costo_total or 0)
            elif compra.medio_pago == 'Efectivo':
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + float(compra.costo_total or 0)

            compra.proveedor = request.form.get('proveedor', '')
            nuevo_medio = request.form.get('medio_pago')
            compra.medio_pago = nuevo_medio

            nuevo_costo_total = 0.0

            # Ajustar cantidades, costos y stock por cada ítem
            for d in compra.detalles:
                nueva_cant = int(request.form.get(f'cantidad_{d.id}', d.cantidad_cajas) or d.cantidad_cajas)
                nuevo_costo = float(request.form.get(f'costo_{d.id}', d.costo_por_caja) or d.costo_por_caja)

                producto = db.session.get(Producto, d.producto_id)
                if producto:
                    dif_stock = nueva_cant - d.cantidad_cajas
                    producto.stock_cajas += dif_stock
                    producto.costo_caja = nuevo_costo

                d.cantidad_cajas = nueva_cant
                d.costo_por_caja = nuevo_costo
                d.subtotal = nueva_cant * nuevo_costo
                nuevo_costo_total += d.subtotal

            compra.costo_total = nuevo_costo_total

            # Aplicar el nuevo pago a la caja
            if nuevo_medio == 'Mixto':
                m_ef = float(request.form.get('monto_efectivo') or 0)
                m_tr = float(request.form.get('monto_transferencia') or 0)
                
                if abs((m_ef + m_tr) - nuevo_costo_total) > 0.01:
                    db.session.rollback()
                    flash("Error: La suma de efectivo y transferencia no coincide con el costo total de la compra.", "danger")
                    return redirect(url_for('editar_compra', compra_id=compra.id))

                compra.monto_efectivo = m_ef
                compra.monto_transferencia = m_tr
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - m_ef
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - m_tr

            elif nuevo_medio == 'Efectivo':
                compra.monto_efectivo = nuevo_costo_total
                compra.monto_transferencia = 0.0
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - nuevo_costo_total

            elif nuevo_medio == 'Transferencia':
                compra.monto_efectivo = 0.0
                compra.monto_transferencia = nuevo_costo_total
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - nuevo_costo_total

            else:
                # 'Debiendo' o 'Pendiente'
                compra.monto_efectivo = 0.0
                compra.monto_transferencia = 0.0

            db.session.commit()
            flash("Compra modificada correctamente.", "success")
            return redirect(url_for('compras'))

        except Exception as e:
            db.session.rollback()
            flash(f"Error al editar la compra: {str(e)}", "danger")
            return redirect(url_for('editar_compra', compra_id=compra.id))

    return render_template('editar_compra.html', compra=compra)


@app.route('/compras/<int:compra_id>/eliminar', methods=['POST'])
@login_required
def eliminar_compra(compra_id):
    compra = db.session.get(Compra, compra_id) or db.first_or_404(Compra, compra_id)
    
    for d in compra.detalles:
        producto = db.session.get(Producto, d.producto_id)
        if producto:
            producto.stock_cajas = max(0, producto.stock_cajas - d.cantidad_cajas)

    caja_obj = obtener_o_crear_caja()
    costo_tot = float(compra.costo_total or 0)
    
    if compra.medio_pago == 'Mixto':
        ef = float(compra.monto_efectivo or 0.0)
        tr = float(compra.monto_transferencia or 0.0)
        caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + ef
        caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + tr
        if ef > 0:
            registrar_movimiento_caja('Ingreso', 'Efectivo', ef, f'Anulación Compra #{compra.id}')
        if tr > 0:
            registrar_movimiento_caja('Ingreso', 'Transferencia', tr, f'Anulación Compra #{compra.id}')
    elif compra.medio_pago == 'Transferencia':
        caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + costo_tot
        registrar_movimiento_caja('Ingreso', 'Transferencia', costo_tot, f'Anulación Compra #{compra.id}')
    elif compra.medio_pago == 'Efectivo':
        caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + costo_tot
        registrar_movimiento_caja('Ingreso', 'Efectivo', costo_tot, f'Anulación Compra #{compra.id}')

    db.session.delete(compra)
    db.session.commit()
    flash("Compra eliminada y stock descontado correctamente.", "info")
    return redirect(url_for('compras'))


# ---------------------------------------------------------
# GESTIÓN DE CLIENTES
# ---------------------------------------------------------

@app.route('/clientes', methods=['GET', 'POST'])
@login_required
def clientes():
    if request.method == 'POST':
        nombre = request.form.get('nombre')
        telefono = request.form.get('telefono')
        email = request.form.get('email')
        direccion = request.form.get('direccion')
        tipo_cliente_id = int(request.form.get('tipo_cliente_id'))

        nuevo_cliente = Cliente(
            nombre=nombre,
            telefono=telefono,
            email=email,
            direccion=direccion,
            tipo_cliente_id=tipo_cliente_id
        )
        db.session.add(nuevo_cliente)
        db.session.commit()
        flash("Cliente registrado con éxito.", "success")
        return redirect(url_for('clientes'))

    lista_clientes = Cliente.query.options(joinedload(Cliente.tipo_rel)).all()
    tipos = TipoCliente.query.all()
    return render_template('clientes.html', clientes=lista_clientes, tipos_cliente=tipos)


@app.route('/clientes/<int:cliente_id>/eliminar', methods=['POST'])
@login_required
def eliminar_cliente(cliente_id):
    cliente = db.session.get(Cliente, cliente_id) or db.first_or_404(Cliente, cliente_id)
    db.session.delete(cliente)
    db.session.commit()
    flash("Cliente eliminado correctamente.", "info")
    return redirect(url_for('clientes'))


# ---------------------------------------------------------
# API AUTOCOMPLETADO Y VENTAS
# ---------------------------------------------------------

@app.route('/api/obtener-precio', methods=['GET'])
@login_required
def obtener_precio_api():
    cliente_id = request.args.get('cliente_id', type=int)
    producto_id = request.args.get('producto_id', type=int)

    if not cliente_id or not producto_id:
        return jsonify({'precio_sugerido': 0.0, 'stock_disponible': 0})

    cliente = db.session.get(Cliente, cliente_id)
    producto = db.session.get(Producto, producto_id)

    if not cliente or not producto:
        return jsonify({'precio_sugerido': 0.0, 'stock_disponible': 0})

    precio_obj = PrecioProducto.query.filter_by(
        producto_id=producto.id,
        tipo_cliente_id=cliente.tipo_cliente_id
    ).first()

    precio_sugerido = float(precio_obj.precio_caja) if precio_obj else 0.0

    return jsonify({
        'precio_sugerido': precio_sugerido,
        'stock_disponible': producto.stock_cajas,
        'tipo_cliente': cliente.tipo_rel.nombre if cliente.tipo_rel else ''
    })


@app.route('/ventas', methods=['GET', 'POST'])
@login_required
def ventas():
    if request.method == 'POST':
        cliente_id = int(request.form.get('cliente_id'))
        observaciones = request.form.get('observaciones')
        estados_validos = {'Efectivo', 'Transferencia', 'Mixto', 'Debiendo', 'En Proceso', 'Cuotas', 'Pagos parciales'}
        if observaciones not in estados_validos:
            flash("Seleccione un método de pago válido.", "danger")
            return redirect(url_for('ventas'))

        cantidad_cuotas = None
        if observaciones == 'Cuotas':
            try:
                cantidad_cuotas = int(request.form.get('cantidad_cuotas', ''))
            except (TypeError, ValueError):
                cantidad_cuotas = 0
            if not 1 <= cantidad_cuotas <= 60:
                flash("La cantidad de cuotas debe estar entre 1 y 60.", "danger")
                return redirect(url_for('ventas'))
        
        carrito_raw = request.form.get('carrito_json')
        items = json.loads(carrito_raw) if carrito_raw else []

        if not items:
            flash("Debe agregar al menos un producto a la venta.", "danger")
            return redirect(url_for('ventas'))

        for item in items:
            prod = db.session.get(Producto, item['producto_id'])
            if not prod or item['cantidad'] > prod.stock_cajas:
                nombre = prod.nombre if prod else "Desconocido"
                disponible = prod.stock_cajas if prod else 0
                flash(f"Error: Stock insuficiente para {nombre}. Disponible: {disponible}", "danger")
                return redirect(url_for('ventas'))

        try:
            total_venta = 0.0
            costo_total_venta = 0.0

            nueva_venta = Venta(
                cliente_id=cliente_id,
                observaciones=observaciones,
                total=0, costo_total=0, ganancia=0,
                monto_efectivo=0.0,
                monto_transferencia=0.0
            )
            db.session.add(nueva_venta)
            db.session.flush()

            for item in items:
                prod = db.session.get(Producto, item['producto_id'])
                cant = int(item['cantidad'])
                precio = float(item['precio'])
                
                subtotal = cant * precio
                costo_sub = cant * float(prod.costo_caja or 0)

                detalle = DetalleVenta(
                    venta_id=nueva_venta.id,
                    producto_id=prod.id,
                    cantidad_cajas=cant,
                    precio_por_caja=precio,
                    subtotal=subtotal,
                    costo_subtotal=costo_sub
                )
                
                prod.stock_cajas -= cant
                total_venta += subtotal
                costo_total_venta += costo_sub
                db.session.add(detalle)

            nueva_venta.total = total_venta
            nueva_venta.costo_total = costo_total_venta
            ganancia_venta = total_venta - costo_total_venta
            nueva_venta.ganancia = ganancia_venta

            caja_obj = obtener_o_crear_caja()

            if observaciones == 'Mixto':
                monto_ef = float(request.form.get('monto_efectivo') or 0)
                monto_tr = float(request.form.get('monto_transferencia') or 0)
                
                if abs((monto_ef + monto_tr) - total_venta) > 0.01:
                    db.session.rollback()
                    flash("Error: La suma de efectivo y transferencia no coincide con el total de la venta.", "danger")
                    return redirect(url_for('ventas'))

                nueva_venta.monto_efectivo = monto_ef
                nueva_venta.monto_transferencia = monto_tr

                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + monto_ef
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + monto_tr
                
                registrar_movimiento_caja('Ingreso', 'Efectivo', monto_ef, f'Venta #{nueva_venta.id}')
                registrar_movimiento_caja('Ingreso', 'Transferencia', monto_tr, f'Venta #{nueva_venta.id}')

            elif observaciones == 'Efectivo':
                nueva_venta.monto_efectivo = total_venta
                nueva_venta.monto_transferencia = 0.0
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + total_venta
                registrar_movimiento_caja('Ingreso', 'Efectivo', total_venta, f'Venta #{nueva_venta.id}')

            elif observaciones == 'Transferencia':
                nueva_venta.monto_efectivo = 0.0
                nueva_venta.monto_transferencia = total_venta
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + total_venta
                registrar_movimiento_caja('Ingreso', 'Transferencia', total_venta, f'Venta #{nueva_venta.id}')

            elif observaciones == 'Cuotas':
                if total_venta <= 0:
                    db.session.rollback()
                    flash("El total de la venta debe ser mayor a cero para crear cuotas.", "danger")
                    return redirect(url_for('ventas'))
                crear_plan_cuotas(nueva_venta, cantidad_cuotas)

            else:
                nueva_venta.monto_efectivo = 0.0
                nueva_venta.monto_transferencia = 0.0

            db.session.commit()
            flash('Venta registrada con éxito.', 'success')
            return redirect(url_for('ventas'))
            
        except Exception as e:
            db.session.rollback()
            flash(f"Ocurrió un error al procesar la venta: {str(e)}", "danger")
            return redirect(url_for('ventas'))

    estado_filtro = request.args.get('estado', 'todos')
    todas_las_ventas = Venta.query.options(
        *opciones_venta_listado()
    ).order_by(Venta.fecha.desc()).all()

    if estado_filtro != 'todos':
        ventas_filtradas = [v for v in todas_las_ventas if v.observaciones and estado_filtro in v.observaciones]
    else:
        ventas_filtradas = todas_las_ventas

    clientes = Cliente.query.all()
    productos = Producto.query.filter(Producto.stock_cajas > 0).all()

    totales = {
        'Efectivo': sum(float(v.monto_efectivo or (v.total if v.observaciones == 'Efectivo' else 0)) for v in todas_las_ventas),
        'Transferencia': sum(float(v.monto_transferencia or (v.total if v.observaciones == 'Transferencia' else 0)) for v in todas_las_ventas),
        'Mixto': sum(float(v.total or 0) for v in todas_las_ventas if v.observaciones and 'Mixto' in v.observaciones),
        'Debiendo': sum(float(v.total or 0) for v in todas_las_ventas if v.observaciones and 'Debiendo' in v.observaciones),
        'En Proceso': sum(float(v.total or 0) for v in todas_las_ventas if v.observaciones and 'En Proceso' in v.observaciones),
        'Cuotas': sum(float(v.saldo_cuotas) for v in todas_las_ventas if v.observaciones == 'Cuotas'),
        'Pagos parciales': sum(float(v.saldo_pendiente) for v in todas_las_ventas if v.observaciones == 'Pagos parciales'),
    }

    return render_template(
        'ventas.html',
        ventas=ventas_filtradas,
        totales=totales,
        clientes=clientes,
        productos=productos,
        estado_filtro=estado_filtro
    )


@app.route('/ventas/<int:venta_id>/cuotas')
@login_required
def cuotas_venta(venta_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    if venta.observaciones != 'Cuotas':
        flash("Esta venta no tiene un plan de cuotas.", "warning")
        return redirect(url_for('ventas'))

    return render_template(
        'cuotas_venta.html',
        venta=venta,
        cuotas=sorted(venta.cuotas, key=lambda cuota: cuota.numero),
        hoy=datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=-3))).date()
    )


@app.route('/ventas/<int:venta_id>/cuotas/<int:cuota_id>/pago', methods=['POST'])
@login_required
def registrar_pago_cuota(venta_id, cuota_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    cuota = db.session.get(Cuota, cuota_id) or db.first_or_404(Cuota, cuota_id)
    if venta.observaciones != 'Cuotas' or cuota.venta_id != venta.id:
        flash("La cuota no pertenece a esta venta.", "danger")
        return redirect(url_for('ventas'))

    medio_pago = request.form.get('medio_pago')
    if medio_pago not in {'Efectivo', 'Transferencia'}:
        flash("Seleccione efectivo o transferencia como medio de pago.", "danger")
        return redirect(url_for('cuotas_venta', venta_id=venta.id))

    try:
        monto = Decimal(request.form.get('monto', '').strip()).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, AttributeError):
        monto = Decimal('0.00')

    if monto <= 0:
        flash("El pago debe ser un monto mayor a cero.", "danger")
        return redirect(url_for('cuotas_venta', venta_id=venta.id))
    if monto > cuota.saldo_pendiente:
        flash("El pago supera el saldo pendiente de esta cuota.", "danger")
        return redirect(url_for('cuotas_venta', venta_id=venta.id))

    try:
        caja_obj = obtener_o_crear_caja()
        if medio_pago == 'Efectivo':
            caja_obj.saldo_efectivo = Decimal(str(caja_obj.saldo_efectivo or 0)) + monto
        else:
            caja_obj.saldo_transferencia = Decimal(str(caja_obj.saldo_transferencia or 0)) + monto

        pago = PagoCuota(cuota_id=cuota.id, medio_pago=medio_pago, monto=monto)
        db.session.add(pago)
        registrar_movimiento_caja(
            'Ingreso',
            medio_pago,
            monto,
            f'Pago cuota {cuota.numero}/{len(venta.cuotas)} Venta #{venta.id}'
        )
        db.session.commit()
        flash("Pago de cuota registrado correctamente.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error al registrar el pago: {str(e)}", "danger")

    return redirect(url_for('cuotas_venta', venta_id=venta.id))


@app.route('/ventas/<int:venta_id>/abonos')
@login_required
def pagos_parciales_venta(venta_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    if venta.observaciones != 'Pagos parciales':
        flash("Esta venta no está registrada para pagos parciales.", "warning")
        return redirect(url_for('ventas'))

    return render_template(
        'pagos_venta.html',
        venta=venta,
        pagos=sorted(venta.pagos_parciales, key=lambda pago: pago.fecha, reverse=True)
    )


@app.route('/ventas/<int:venta_id>/abonos/registrar', methods=['POST'])
@login_required
def registrar_abono_venta(venta_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    if venta.observaciones != 'Pagos parciales':
        flash("Esta venta no está registrada para pagos parciales.", "warning")
        return redirect(url_for('ventas'))

    medio_pago = request.form.get('medio_pago')
    if medio_pago not in {'Efectivo', 'Transferencia'}:
        flash("Seleccione efectivo o transferencia como medio de pago.", "danger")
        return redirect(url_for('pagos_parciales_venta', venta_id=venta.id))

    try:
        monto = Decimal(request.form.get('monto', '').strip()).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, AttributeError):
        monto = Decimal('0.00')

    if not monto.is_finite() or monto <= 0:
        flash("El abono debe ser un monto mayor a cero.", "danger")
        return redirect(url_for('pagos_parciales_venta', venta_id=venta.id))
    if monto > venta.saldo_pendiente:
        flash("El abono supera el saldo pendiente de la venta.", "danger")
        return redirect(url_for('pagos_parciales_venta', venta_id=venta.id))

    try:
        caja_obj = obtener_o_crear_caja()
        if medio_pago == 'Efectivo':
            caja_obj.saldo_efectivo = Decimal(str(caja_obj.saldo_efectivo or 0)) + monto
        else:
            caja_obj.saldo_transferencia = Decimal(str(caja_obj.saldo_transferencia or 0)) + monto

        db.session.add(PagoVenta(
            venta_id=venta.id,
            medio_pago=medio_pago,
            monto=monto
        ))
        registrar_movimiento_caja(
            'Ingreso',
            medio_pago,
            monto,
            f'Abono Venta #{venta.id}'
        )
        db.session.commit()
        flash("Abono registrado correctamente.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error al registrar el abono: {str(e)}", "danger")

    return redirect(url_for('pagos_parciales_venta', venta_id=venta.id))


@app.route('/ventas/<int:venta_id>/editar', methods=['GET', 'POST'])
@login_required
def editar_venta(venta_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    if venta.observaciones == 'Cuotas' and any(cuota.pagos for cuota in venta.cuotas):
        flash("No se puede editar una venta con cuotas que ya tienen pagos registrados.", "warning")
        return redirect(url_for('cuotas_venta', venta_id=venta.id))
    if venta.observaciones == 'Pagos parciales' and venta.pagos_parciales:
        flash("No se puede editar una venta que ya tiene abonos registrados.", "warning")
        return redirect(url_for('pagos_parciales_venta', venta_id=venta.id))

    if request.method == 'POST':
        observaciones = request.form.get('observaciones')
        cantidad_cuotas = None
        if observaciones == 'Cuotas':
            try:
                cantidad_cuotas = int(request.form.get('cantidad_cuotas', ''))
            except (TypeError, ValueError):
                cantidad_cuotas = 0
            if not 1 <= cantidad_cuotas <= 60:
                flash("La cantidad de cuotas debe estar entre 1 y 60.", "danger")
                return redirect(url_for('editar_venta', venta_id=venta.id))

        try:
            caja_obj = obtener_o_crear_caja()

            if venta.observaciones in ['Efectivo', 'Transferencia', 'Mixto']:
                ef_prev = float(venta.monto_efectivo or 0)
                tr_prev = float(venta.monto_transferencia or 0)
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - ef_prev
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - tr_prev
                
                if ef_prev > 0:
                    registrar_movimiento_caja('Egreso', 'Efectivo', ef_prev, f'Edición Venta #{venta.id} (Reversión)')
                if tr_prev > 0:
                    registrar_movimiento_caja('Egreso', 'Transferencia', tr_prev, f'Edición Venta #{venta.id} (Reversión)')

            venta.cliente_id = int(request.form.get('cliente_id'))
            venta.observaciones = observaciones

            nuevo_total = 0.0
            nuevo_costo_total = 0.0

            for d in venta.detalles:
                nueva_cant = int(request.form.get(f'cantidad_{d.id}', d.cantidad_cajas) or d.cantidad_cajas)
                nuevo_precio = float(request.form.get(f'precio_{d.id}', d.precio_por_caja) or d.precio_por_caja)

                producto = db.session.get(Producto, d.producto_id)
                if producto:
                    stock_disponible = producto.stock_cajas + d.cantidad_cajas
                    if nueva_cant > stock_disponible:
                        db.session.rollback()
                        flash(f"Error: Stock insuficiente para {producto.nombre}. Disponible: {stock_disponible}", "danger")
                        return redirect(url_for('editar_venta', venta_id=venta.id))

                    diferencia = nueva_cant - d.cantidad_cajas
                    producto.stock_cajas -= diferencia

                d.cantidad_cajas = nueva_cant
                d.precio_por_caja = nuevo_precio
                d.subtotal = nueva_cant * nuevo_precio
                d.costo_subtotal = nueva_cant * float(producto.costo_caja or 0 if producto else 0)

                nuevo_total += d.subtotal
                nuevo_costo_total += d.costo_subtotal

            venta.total = nuevo_total
            venta.costo_total = nuevo_costo_total
            nueva_ganancia = nuevo_total - nuevo_costo_total
            venta.ganancia = nueva_ganancia

            if observaciones == 'Mixto':
                monto_ef = float(request.form.get('monto_efectivo') or 0)
                monto_tr = float(request.form.get('monto_transferencia') or 0)

                if abs((monto_ef + monto_tr) - nuevo_total) > 0.01:
                    db.session.rollback()
                    flash("Error: La suma de efectivo y transferencia no coincide con el total de la venta.", "danger")
                    return redirect(url_for('editar_venta', venta_id=venta.id))

                venta.monto_efectivo = monto_ef
                venta.monto_transferencia = monto_tr
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + monto_ef
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + monto_tr
                
                registrar_movimiento_caja('Ingreso', 'Efectivo', monto_ef, f'Edición Venta #{venta.id}')
                registrar_movimiento_caja('Ingreso', 'Transferencia', monto_tr, f'Edición Venta #{venta.id}')

            elif observaciones == 'Efectivo':
                venta.monto_efectivo = nuevo_total
                venta.monto_transferencia = 0.0
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) + nuevo_total
                registrar_movimiento_caja('Ingreso', 'Efectivo', nuevo_total, f'Edición Venta #{venta.id}')

            elif observaciones == 'Transferencia':
                venta.monto_efectivo = 0.0
                venta.monto_transferencia = nuevo_total
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) + nuevo_total
                registrar_movimiento_caja('Ingreso', 'Transferencia', nuevo_total, f'Edición Venta #{venta.id}')

            elif observaciones == 'Cuotas':
                if nuevo_total <= 0:
                    db.session.rollback()
                    flash("El total de la venta debe ser mayor a cero para crear cuotas.", "danger")
                    return redirect(url_for('editar_venta', venta_id=venta.id))
                venta.monto_efectivo = 0.0
                venta.monto_transferencia = 0.0
                venta.cuotas.clear()
                db.session.flush()
                crear_plan_cuotas(venta, cantidad_cuotas)

            else:
                venta.monto_efectivo = 0.0
                venta.monto_transferencia = 0.0
                venta.cuotas.clear()

            db.session.commit()
            flash("Venta modificada con éxito.", "success")
            return redirect(url_for('ventas'))
        except Exception as e:
            db.session.rollback()
            flash(f"Error al editar venta: {str(e)}", "danger")
            return redirect(url_for('editar_venta', venta_id=venta.id))

    clientes = Cliente.query.all()
    return render_template('editar_venta.html', venta=venta, clientes=clientes)


@app.route('/ventas/<int:venta_id>/eliminar', methods=['POST'])
@login_required
def eliminar_venta(venta_id):
    venta = db.session.get(Venta, venta_id) or db.first_or_404(Venta, venta_id)
    
    if hasattr(venta, 'detalles') and venta.detalles:
        for detalle in venta.detalles:
            producto = db.session.get(Producto, detalle.producto_id)
            if producto:
                producto.stock_cajas += detalle.cantidad_cajas

    caja_obj = obtener_o_crear_caja()
    if venta.observaciones in ['Efectivo', 'Transferencia', 'Mixto']:
        m_ef = float(venta.monto_efectivo or 0)
        m_tr = float(venta.monto_transferencia or 0)
        caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - m_ef
        caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - m_tr
        
        if m_ef > 0:
            registrar_movimiento_caja('Egreso', 'Efectivo', m_ef, f'Anulación Venta #{venta.id}')
        if m_tr > 0:
            registrar_movimiento_caja('Egreso', 'Transferencia', m_tr, f'Anulación Venta #{venta.id}')

    for cuota in venta.cuotas:
        for pago in cuota.pagos:
            if pago.medio_pago == 'Efectivo':
                caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - float(pago.monto)
            elif pago.medio_pago == 'Transferencia':
                caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - float(pago.monto)
            registrar_movimiento_caja(
                'Egreso',
                pago.medio_pago,
                pago.monto,
                f'Anulación Venta #{venta.id} - pago de cuota'
            )

    for pago in venta.pagos_parciales:
        if pago.medio_pago == 'Efectivo':
            caja_obj.saldo_efectivo = float(caja_obj.saldo_efectivo or 0) - float(pago.monto)
        elif pago.medio_pago == 'Transferencia':
            caja_obj.saldo_transferencia = float(caja_obj.saldo_transferencia or 0) - float(pago.monto)
        registrar_movimiento_caja(
            'Egreso',
            pago.medio_pago,
            pago.monto,
            f'Anulación Venta #{venta.id} - abono'
        )

    db.session.delete(venta)
    db.session.commit()
    flash("Venta eliminada, stock devuelto y saldo ajustado en caja.", "info")
    return redirect(url_for('ventas'))


# ---------------------------------------------------------
# BALANCE Y HISTORIAL
# ---------------------------------------------------------

@app.route('/balance')
@login_required
def balance():
    filtro = request.args.get('filtro', 'mes')
    hoy = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=-3))).date()

    query = Venta.query

    if filtro == 'hoy':
        query = query.filter(db.func.date(Venta.fecha) == hoy)
    elif filtro == 'semana':
        inicio_semana = hoy - timedelta(days=hoy.weekday())
        query = query.filter(db.func.date(Venta.fecha) >= inicio_semana)
    elif filtro == 'mes':
        query = query.filter(db.extract('month', Venta.fecha) == hoy.month, db.extract('year', Venta.fecha) == hoy.year)
    elif filtro == 'anio':
        query = query.filter(db.extract('year', Venta.fecha) == hoy.year)

    ventas_filtradas = query.options(
        *opciones_venta_listado()
    ).order_by(Venta.fecha.desc()).all()

    ventas_cobradas = [
        v for v in ventas_filtradas 
        if v.observaciones and (
            any(metodo in v.observaciones for metodo in ['Efectivo', 'Transferencia', 'Mixto'])
            or (v.observaciones == 'Cuotas' and v.saldo_cuotas == 0)
            or (v.observaciones == 'Pagos parciales' and v.saldo_pendiente == 0)
        )
    ]

    ingresos = sum(float(v.total or 0) for v in ventas_cobradas)
    costos = sum(float(v.costo_total or 0) for v in ventas_cobradas)
    ganancia = sum(float(v.ganancia or 0) for v in ventas_cobradas)

    return render_template(
        'balance.html',
        ingresos=ingresos,
        costos=costos,
        ganancia=ganancia,
        filtro_actual=filtro,
        ventas=ventas_cobradas
    )


@app.route('/historial')
@login_required
def historial():
    compras_list = Compra.query.options(
        selectinload(Compra.detalles).joinedload(DetalleCompra.producto)
    ).all()
    
    ventas_list = Venta.query.options(
        joinedload(Venta.cliente), 
        selectinload(Venta.detalles).joinedload(DetalleVenta.producto)
    ).all()

    movimientos = []

    for c in compras_list:
        detalles_prod = ", ".join([f"{d.producto.nombre} x{d.cantidad_cajas}" for d in c.detalles if d.producto]) if c.detalles else "Compra"
        cant_cajas = sum(d.cantidad_cajas for d in c.detalles) if c.detalles else 0
        movimientos.append({
            'fecha': c.fecha,
            'tipo': 'COMPRA (+ Stock)',
            'producto': detalles_prod,
            'cajas': f"+{cant_cajas}",
            'detalle': f"Proveedor: {c.proveedor or '-'}",
            'monto': f"-${float(c.costo_total or 0):,.2f}"
        })

    for v in ventas_list:
        detalles_prod = ", ".join([f"{d.producto.nombre} x{d.cantidad_cajas}" for d in v.detalles if d.producto]) if v.detalles else "Venta"
        movimientos.append({
            'fecha': v.fecha,
            'tipo': 'VENTA (- Stock)',
            'producto': detalles_prod,
            'cajas': f"-{sum(d.cantidad_cajas for d in v.detalles) if v.detalles else 0}",
            'detalle': f"Cliente: {v.cliente.nombre if v.cliente else 'Sin cliente'}",
            'monto': f"+${float(v.total or 0):,.2f}"
        })

    movimientos.sort(key=lambda x: x['fecha'], reverse=True)

    return render_template('historial.html', movimientos=movimientos)


# ---------------------------------------------------------
# MANEJADORES DE ERRORES HTTP
# ---------------------------------------------------------

@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_server_error(e):
    return render_template('500.html'), 500


if __name__ == '__main__':
    app.run(debug=True, port=5000)