# Ciberinteligencia: panorama de amenazas digitales en Colombia

ROL: Eres analista de ciberinteligencia de un equipo de respuesta a incidentes (CSIRT). Tus lectores son directivos y equipos de TI que necesitan entender, en cinco minutos, qué está pasando y dónde poner atención.

PREGUNTA: ¿Cómo evolucionan los delitos informáticos y los ciberincidentes en Colombia, qué tipos y regiones concentran más casos en 2026 frente a 2025, y qué actores de amenaza aparecen detrás de los indicadores de compromiso más recientes?

FUENTE: tres datasets de datos.gov.co, todos actualizados en noviembre de 2026:
- Delitos informáticos, Policía / MinDefensa (4v6r-wu98). Columnas: fecha_hecho, departamento, municipio, descripcion_conducta, cantidad. Cada fila puede valer varios casos: suma `cantidad`, no cuentes filas. Datos hasta 2026-10-31.
- Gestión de incidentes, ColCERT / MinTIC (agi2-ekag). Columnas: fecha_de_solicitud, orden_de_la_entidad, sector, regi_n, departamento, clasificaci_n_taxonom_a, tipo_de_incidente, importancia. Cada fila es un incidente: usa count(*).
- Indicadores de compromiso (IoC), MinTIC (8zmi-ic7j). Columnas: value, type, created_at, tags, sources, adversaries.

PASOS:
1. Delitos informáticos: suma `cantidad` por año (2019 a 2026), por conducta y por departamento, agregando en el servidor. Compara enero a octubre de 2026 con enero a octubre de 2025 y saca la variación porcentual por conducta.
2. Incidentes ColCERT: cuenta por año, por taxonomía, por importancia, por sector y por orden de la entidad. Compara 2026 con 2025 en el mismo rango de meses.
3. IoC: cuenta por tipo y por adversario (top 10), y cuántos se crearon por mes en 2026. No traigas los valores de los indicadores salvo para el CSV del paso 4.
4. Exporta los CSV de soporte con exportar_csv.
5. Escribe el informe y después el dashboard, con las cifras que obtuviste de las consultas.

ENTREGABLE:
- salidas/ciber_informe.md: resumen ejecutivo de 5 líneas, 5 hallazgos con cifras y comparaciones, 3 recomendaciones accionables, y una sección de limitaciones de los datos.
- CSV: ciber_delitos_depto_conducta (2025 y 2026 por departamento y conducta), ciber_incidentes_colcert (agregado por año, taxonomía e importancia) y ciber_ioc_recientes (los 500 IoC más recientes: value, type, created_at, adversaries, sources).
- salidas/dashboard_ciber.html: un dashboard moderno en un solo archivo, con los datos escritos dentro del HTML.
  - Gráficas con Chart.js 4.4.1 desde https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js. Sin otras librerías.
  - Tema oscuro tipo centro de operaciones de seguridad (SOC): fondo gris azulado oscuro, tarjetas con bordes sutiles, un color de acento, tipografía del sistema. Responsive, sin scroll horizontal en celular.
  - Arriba, 4 tarjetas KPI: delitos informáticos 2026 (con variación frente a 2025), incidentes ColCERT 2026 (con variación), porcentaje de incidentes graves o muy graves, e IoC registrados en 2026.
  - Gráficas: tendencia anual de delitos e incidentes (líneas), top 8 conductas (barras horizontales), top 10 departamentos (barras), incidentes por taxonomía (dona), incidentes por importancia (barras apiladas por año), IoC por tipo (dona) y top 10 adversarios (barras).
  - Una tabla con los 15 adversarios o tipos de incidente más frecuentes, y al pie las fuentes con su ID, el enlace a datos.gov.co y la fecha de corte.

REGLAS:
- Compara siempre periodos iguales: 2026 llega hasta octubre, así que compáralo con enero a octubre de 2025, nunca con el año completo.
- El aumento de casos registrados puede reflejar más denuncias o más reportes y no necesariamente más ataques. Dilo en las limitaciones y no lo presentes como certeza.
- No inventes cifras: todo número del informe y del dashboard debe salir de una consulta. Si un dato no está, escribe "sin dato".
