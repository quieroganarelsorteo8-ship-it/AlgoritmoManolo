# Administrador privado de catÃƒÂ¡logo

Panel en espaÃƒÂ±ol y API REST para administrar productos. El backend sigue siendo FastAPI; producciÃƒÂ³n usa PostgreSQL y Supabase Storage privado. Vercel sirve la aplicaciÃƒÂ³n como funciÃƒÂ³n Python. El navegador carga imÃƒÂ¡genes directamente a Storage mediante URL firmada temporal, evitando el lÃƒÂ­mite de tamaÃƒÂ±o de las funciones. Nunca se envÃƒÂ­a la clave de servicio al navegador.

## Proveedores y costos

- **Vercel** aloja el panel y API. Para uso comercial el plan Hobby no es vÃƒÂ¡lido; Vercel indica uso personal/no comercial. Pro cuesta USD 20/mes e incluye USD 20 de crÃƒÂ©dito de uso, antes de impuestos y eventuales cargos extra. [Planes Vercel](https://vercel.com/pricing).
- **Supabase** aporta PostgreSQL y el bucket privado de imÃƒÂ¡genes en el mismo proyecto. Free incluye 500 MB de base, 1 GB de archivos y puede pausarse despuÃƒÂ©s de una semana de inactividad; es para pruebas. Pro parte de USD 25/mes, incluye 8 GB de base, 100 GB de archivos, 250 GB de transferencia y backups diarios con 7 dÃƒÂ­as de retenciÃƒÂ³n. Excesos se cobran aparte. [Precios Supabase](https://supabase.com/pricing), [lÃƒÂ­mites de Storage](https://supabase.com/docs/guides/storage/pricing).
- Presupuesto base sugerido para producciÃƒÂ³n: **USD 45/mes + impuestos/excesos** (Vercel Pro + Supabase Pro). La tarifa puede cambiar; revisar los enlaces antes de contratar.

La API pÃƒÂºblica entrega solo productos publicados. Las fotos permanecen en bucket privado; `/media/{id}/web` comprueba el estado actual en PostgreSQL antes de servir la foto. Los URLs son estables y cambian cuando cambia la imagen. El catÃƒÂ¡logo y sus fotos no viven en el disco efÃƒÂ­mero de Vercel.

## Preparar Supabase

1. CreÃƒÂ¡ un proyecto Supabase en una regiÃƒÂ³n prÃƒÂ³xima a la regiÃƒÂ³n de funciones de Vercel.
2. En Storage, creÃƒÂ¡ un bucket **privado** llamado `catalog-images`. PermitÃƒÂ­ archivos de hasta 300 MB para que quepan los ZIP de respaldo; el backend limita cada foto a 20 MB. No publiques el bucket.
3. En Project Settings Ã¢â€ â€™ API, copiÃƒÂ¡ la URL del proyecto y la clave `service_role` (secreto). No la compartas ni la pongas en `NEXT_PUBLIC_*`.
4. En Database, copiÃƒÂ¡ la conexiÃƒÂ³n Postgres **pooled/session o transaction** que indica Supabase. UsÃƒÂ¡ TLS. La aplicaciÃƒÂ³n crea sus tablas y las cuatro categorÃƒÂ­as al arrancar.
5. ActivÃƒÂ¡ backups diarios con el plan Pro y guardÃƒÂ¡ tambiÃƒÂ©n respaldos ZIP descargados en otro almacenamiento.

Variables de entorno requeridas en Vercel (Production y Preview con bases separadas):

| Variable | Valor |
| --- | --- |
| `DATABASE_URL` | URI de PostgreSQL Supabase con SSL, preferiblemente connection pooler |
| `SUPABASE_URL` | URL `https://<project-ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | clave secreta de servicio Supabase; solo server-side |
| `SUPABASE_BUCKET` | `catalog-images` |
| `ADMIN_PASSWORD` | contraseÃƒÂ±a aleatoria de 16+ caracteres |
| `SESSION_SECRET` | secreto aleatorio de al menos 32 caracteres |
| `COOKIE_SECURE` | `1` en Vercel/HTTPS |
| `MAX_UPLOAD_MB` | `20` |
| `CRON_SECRET` | Secreto aleatorio de 16+ caracteres que Vercel Schedules envía al endpoint de respaldo |
| `CORS_ORIGINS` | Opcional: dominios exactos de la web comercial, separados por coma; habilita ÃƒÂºnicamente GET pÃƒÂºblico cross-origin |

GenerÃƒÂ¡ `SESSION_SECRET` localmente con PowerShell:

```powershell
[Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(48))
```

No guardes claves en Git ni en `.env` versionado. ConfigurÃƒÂ¡ las variables en Vercel Ã¢â€ â€™ Project Settings Ã¢â€ â€™ Environment Variables y redeployÃƒÂ¡ despuÃƒÂ©s de cambiarlas.

## GitHub Ã¢â€ â€™ Vercel

1. SubÃƒÂ­ el **contenido de esta carpeta** como raÃƒÂ­z del repositorio GitHub. No subas archivos `.env`, datos personales ni claves.
2. En Vercel, elegÃƒÂ­ **Add New Ã¢â€ â€™ Project**, conectÃƒÂ¡ GitHub y seleccionÃƒÂ¡ el repositorio.
3. Si `outputs/` estÃƒÂ¡ dentro de un repositorio superior, ajustÃƒÂ¡ **Root Directory** a `outputs`.
4. No hace falta build command; se usa `requirements.txt` y `vercel.json`.
5. AgregÃƒÂ¡ las variables de entorno anteriores y desplegÃƒÂ¡. La inicializaciÃƒÂ³n crea las tablas. AbrÃƒÂ­ la URL del deployment y autenticÃƒÂ¡ con `ADMIN_PASSWORD`.
6. ConectÃƒÂ¡ un dominio propio desde Vercel si querÃƒÂ©s una URL permanente. Vercel entrega HTTPS; la cookie queda `Secure`, `HttpOnly` y `SameSite=Strict`.

Los despliegues Preview deben usar un proyecto/base Supabase de prueba distinto. No conectes previews no confiables a Production.

## Uso local

Python 3.12+:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
$env:DATABASE_URL = "<URI PostgreSQL Supabase con SSL>"
$env:SUPABASE_URL = "https://<project-ref>.supabase.co"
$env:SUPABASE_SERVICE_ROLE_KEY = "<clave secreta service_role>"
$env:SUPABASE_BUCKET = "catalog-images"
$env:ADMIN_PASSWORD = "<contraseÃƒÂ±a aleatoria de 16+ caracteres>"
$env:SESSION_SECRET = "<secreto aleatorio de 32+ caracteres>"
$env:COOKIE_SECURE = "0"
uvicorn app:app --host 127.0.0.1 --port 8000
```

El entorno local tambiÃƒÂ©n usa los servicios reales configurados; no hay persistencia simulada. Al cerrar el proceso, la informaciÃƒÂ³n sigue en Supabase.

### Migrar datos del primer administrador local

No hay una base SQLite v1 dentro de esta entrega. Si ejecutaste la versiÃƒÂ³n anterior y conservÃƒÂ¡s `data/catalog.db`, respaldala primero y ejecutÃƒÂ¡ la migraciÃƒÂ³n **antes de eliminarla**. ConfigurÃƒÂ¡ las variables del proyecto destino, `COOKIE_SECURE=0`, y `LEGACY_SQLITE_PATH` si la base no estÃƒÂ¡ en `data/catalog.db`; despuÃƒÂ©s corrÃƒÂ© `python migrate_sqlite.py`. La herramienta prevalida archivos/IDs, sube las imÃƒÂ¡genes al bucket privado y agrega productos e historial; no pisa IDs de productos existentes. RevisÃƒÂ¡ el catÃƒÂ¡logo y el ZIP antes de borrar la copia SQLite.

## Carga de fotografÃƒÂ­as y respaldos

Las fotos se seleccionan/revisan localmente y se transfieren directamente a Storage mediante URL firmada; el servidor comprueba y optimiza cada imagen. JPG, JPEG, PNG y WEBP, mÃ¡ximo 20 MB y 50 megapÃ­xeles. La carga mÃºltiple conserva progreso por bytes, errores por archivo, remociÃ³n previa, detecciÃ³n de duplicados y asignaciÃ³n individual o comÃºn de categorÃ­a. Hasta 6 MB conserva PUT; los archivos mayores usan TUS de Supabase con token firmado (sin enviar la clave de servicio al navegador), fragmentos de 6 MiB y reintentos que consultan el offset. La reanudaciÃ³n opera durante la sesiÃ³n del navegador; al cerrar la pestaÃ±a o vencer la URL TUS (24 horas), debe iniciarse otra carga. El endpoint TUS requiere que el CORS de Storage permita el origen del panel y exponga `Location` y `Upload-Offset`.


Las rutas públicas `/media/{image_id}/web` y `/thumb` usan `Cache-Control: public, max-age=31536000, s-maxage=31536000, immutable`. Los IDs/rutas cambian al reemplazar una imagen. La miniatura administrativa autenticada conserva `private, no-store`; Storage no se publica.

Respaldo automatico: Vercel Schedules ejecuta `GET /api/cron/full-backup` a las 04:00 UTC. Configura `CRON_SECRET` (16+ caracteres) en Vercel; cada ejecucion guarda un ZIP completo en el bucket privado y conserva siete. No suma un proveedor externo. Hobby incluye 5.000 ejecuciones/mes; Pro cuesta USD 5 por millon de ejecuciones (30 al mes son fracciones de centavo), mas el uso de Storage/transferencia dentro de las cuotas de Supabase. Las copias viven en el mismo proyecto Supabase, asi que descarga una copia fuera de ese proyecto para cubrir su perdida o eliminacion.

## API e integraciÃƒÂ³n

Contrato detallado en [API.md](API.md). API pÃƒÂºblica:

- `GET /api/public/categories`
- `GET /api/public/products?category=bazar&page=1&limit=24`
- `GET /api/public/products/{id}`
- imÃƒÂ¡genes estables en `/media/{image_id}/web`

Ejemplo web:

```js
const { items, pages } = await fetch(
  `${CATALOG_API}/api/public/products?category=bazar&page=1&limit=24`
).then(r => r.json());
```

Las rutas `/api/admin/*` exigen la cookie de administrador y verifican autorizaciÃƒÂ³n en backend. `/docs` expone el esquema OpenAPI.

## Pruebas y lÃƒÂ­mites de esta entrega

Las pruebas de integración viven en `tests/`; ejecutá `pip install -r requirements-dev.txt` y `pytest -q` apuntando solo a un proyecto/base/bucket exclusivos de prueba. La restauración integral reemplaza la base completa y solo corre con `RUN_DESTRUCTIVE_RESTORE_TESTS=1`. En este entorno no hay intérprete Python ni credenciales de Supabase de pruebas, así que no se pudieron ejecutar pruebas reales contra servicios ni un despliegue.

Vercel limita tiempos, memoria y tamaÃƒÂ±os de funciÃƒÂ³n segÃƒÂºn el plan. Los respaldos ZIP se arman dentro de la funciÃƒÂ³n y se limitan a 300 MB; para bibliotecas mayores hace falta exportaciÃƒÂ³n asÃƒ­ncrona o un worker persistente fuera del runtime serverless.
