# Catálogo Manolo

Panel privado para administrar productos y una API REST pública que permite a una futura tienda consultar únicamente los productos publicados.

## Arquitectura

- **Aplicación y API:** FastAPI (Python).
- **Base de datos:** PostgreSQL en Supabase.
- **Fotografías y respaldos:** Supabase Storage, en un bucket privado.
- **Despliegue:** Vercel.
- **Repositorio:** GitHub.

El navegador nunca recibe la clave de servicio de Supabase. Las operaciones administrativas requieren autenticación. La API pública expone solamente productos publicados.

## Funcionalidades

- Categorías iniciales: Bazar, Librería, Juguetería y Navidad.
- Productos con nombre, precio, categoría, fotografía, estado e historial.
- Estados: borrador, pendiente, publicado y despublicado.
- Búsqueda, filtros, ordenamiento y operaciones individuales o masivas.
- Carga de imágenes mediante URL firmada; cargas grandes mediante TUS.
- Exportación e importación de metadatos.
- Respaldo ZIP integral y restauración protegida.
- Endpoint público para consumir productos y categorías desde otra web.

## Configuración

Crear las siguientes variables en el entorno de despliegue. No subir valores reales al repositorio ni compartirlos por chat.

| Variable | Uso |
| --- | --- |
| `DATABASE_URL` | Cadena de conexión PostgreSQL de Supabase. |
| `SUPABASE_URL` | URL del proyecto Supabase. |
| `SUPABASE_SERVICE_ROLE_KEY` | Clave privada de servicio; solo backend. |
| `SUPABASE_BUCKET` | Bucket privado de Storage. Valor sugerido: `catalog-images`. |
| `ADMIN_PASSWORD` | Contraseña de acceso al panel; mínimo 16 caracteres. |
| `SESSION_SECRET` | Secreto aleatorio para firmar sesiones; mínimo 32 caracteres. |
| `COOKIE_SECURE` | Usar `1` en producción con HTTPS. |
| `MAX_UPLOAD_MB` | Límite de imagen en MB. Valor predeterminado: 20. |
| `CRON_SECRET` | Secreto para autorizar el respaldo automático. |
| `CORS_ORIGINS` | Orígenes permitidos, separados por coma, si se necesita CORS. |

La aplicación crea las tablas e inserta las categorías iniciales al iniciar, siempre que la conexión PostgreSQL esté configurada correctamente. Crear previamente en Supabase el bucket privado indicado en `SUPABASE_BUCKET`.

## Desarrollo local

Requiere Python 3.12 o compatible y una base PostgreSQL/Supabase configurada.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```

La aplicación valida las variables obligatorias al importar `app.py`; por eso deben estar configuradas antes de iniciar el servidor.

## Despliegue en Vercel

1. Importar este repositorio en Vercel.
2. Mantener el directorio raíz del proyecto como raíz de despliegue.
3. Configurar todas las variables de entorno anteriores en Vercel.
4. Confirmar que el bucket de Supabase existe y es privado.
5. Desplegar y probar primero el acceso al panel y las rutas de API.
6. Configurar las reglas CORS de Supabase Storage para el dominio del panel si se usa carga TUS desde el navegador.

El punto de entrada ASGI está en `api/index.py`. La configuración de rutas y funciones está en `vercel.json`.

## API pública

- `GET /api/public/categories`
- `GET /api/public/products?category=bazar&page=1&limit=24`
- `GET /api/public/products/{id}`

Los productos no publicados no aparecen en listados públicos ni se pueden consultar por ID. La documentación completa de rutas administrativas está en [API.md](API.md).

## Respaldos

El endpoint administrativo `GET /api/admin/backup` genera un ZIP integral. El respaldo automático diario usa `CRON_SECRET` y almacena hasta siete copias en el bucket privado. Descargá periódicamente una copia fuera del proyecto Supabase: guardar el único respaldo junto a los datos originales no protege ante la pérdida completa del proyecto.

## Pruebas

Las pruebas de contrato están en `tests/test_contract.py`. Requieren un proyecto Supabase de prueba exclusivo y variables de entorno propias de ese proyecto. **Nunca ejecutar pruebas de integración contra producción.**

La prueba de restauración reemplaza el catálogo completo y solo se habilita con `RUN_DESTRUCTIVE_RESTORE_TESTS=1`; ejecutarla únicamente en una base descartable y con autorización explícita.

## Estado de producción

Que el repositorio esté completo no significa que el servicio esté desplegado o listo para producción. Antes de publicar hay que configurar Supabase y Vercel, verificar las variables, probar autenticación, Storage, carga de imágenes, publicación de productos, API pública y recuperación de respaldos.
