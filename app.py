"""Private product catalog manager: PostgreSQL + private object storage + REST API."""
from __future__ import annotations

import hashlib, io, json, os, secrets, uuid, zipfile, time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from PIL import Image, ImageOps, UnidentifiedImageError
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
import requests
import psycopg
from psycopg.rows import dict_row
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "catalog-images")
MAX_BYTES = int(os.getenv("MAX_UPLOAD_MB", "20")) * 1024 * 1024
CRON_SECRET = os.getenv("CRON_SECRET", "")
PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SECRET = os.getenv("SESSION_SECRET", "")
CATALOG = [("bazar", "Bazar"), ("libreria", "LibrerÃ­a"), ("jugueteria", "JugueterÃ­a"), ("navidad", "Navidad")]
STATES = {"draft", "pending", "published", "unpublished"}
if not SECRET or len(SECRET) < 32:
    raise RuntimeError("SESSION_SECRET debe estar configurada con al menos 32 caracteres")
if not DATABASE_URL or not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise RuntimeError("ConfigurÃ¡ DATABASE_URL, SUPABASE_URL y SUPABASE_SERVICE_ROLE_KEY")
if os.getenv("VERCEL") and os.getenv("COOKIE_SECURE", "1") != "1":
    raise RuntimeError("COOKIE_SECURE=1 es obligatorio bajo Vercel/HTTPS")
if not PASSWORD or len(PASSWORD)<16:
    raise RuntimeError("ADMIN_PASSWORD debe tener al menos 16 caracteres")
app = FastAPI(title="Administrador de catÃ¡logo", version="1.0.0", description="API privada de administraciÃ³n y catÃ¡logo pÃºblico.")
app.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie="catalog_session", same_site="strict", https_only=os.getenv("COOKIE_SECURE", "1") == "1", max_age=60 * 60 * 8)
origins = [x.strip() for x in os.getenv("CORS_ORIGINS", "").split(",") if x.strip()]
if origins:
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET"], allow_headers=["Content-Type"])

@app.middleware("http")
async def protect_admin_origin(request, call_next):
    if request.url.path.startswith("/api/admin/") and request.method not in {"GET","HEAD","OPTIONS"}:
        origin=request.headers.get("origin")
        if origin and urlsplit(origin).netloc.lower()!=request.headers.get("host","").lower():
            return JSONResponse({"detail":"Origen no autorizado"},status_code=403)
    return await call_next(request)

@contextmanager
def db():
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=8, prepare_threshold=None)
    try:
        yield DB(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally: conn.close()

class DB:
    def __init__(self, conn): self.conn=conn
    def execute(self, query, params=()):
        ignore=query.startswith("INSERT OR IGNORE INTO")
        query=query.replace("INSERT OR IGNORE INTO", "INSERT INTO")
        query=query.replace("p.name COLLATE NOCASE", "LOWER(p.name)")
        query=query.replace("?", "%s")
        if ignore: query += " ON CONFLICT DO NOTHING"
        return self.conn.execute(query, params)

def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")

def init():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS categories(id TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS images(id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL, original TEXT NOT NULL, web TEXT NOT NULL, thumb TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', price NUMERIC(14,2), category_id TEXT NOT NULL REFERENCES categories(id), image_id TEXT REFERENCES images(id), status TEXT NOT NULL DEFAULT 'draft', position INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS products_category ON products(category_id,status,position)")
        c.execute("CREATE INDEX IF NOT EXISTS products_name ON products(LOWER(name))")
        c.execute("CREATE TABLE IF NOT EXISTS history(id BIGSERIAL PRIMARY KEY, product_id TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, snapshot JSONB NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS login_attempts(ip_hash TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, window_start DOUBLE PRECISION NOT NULL, blocked_until DOUBLE PRECISION NOT NULL DEFAULT 0)")
        for i, (slug, name) in enumerate(CATALOG):
            c.execute("INSERT OR IGNORE INTO categories(id,slug,name,position) VALUES(?,?,?,?)", (slug,slug,name,i))
init()

def require_admin(request: Request):
    if not request.session.get("admin"):
        raise HTTPException(401, "IniciÃ¡ sesiÃ³n para continuar")

def resolve_category(c, value):
    row = c.execute("SELECT id FROM categories WHERE id=? OR slug=?", (value, value)).fetchone()
    if not row: raise HTTPException(422, "SeleccionÃ¡ una categorÃ­a vÃ¡lida")
    return row["id"]

def public_row(c, row, base_url=""):
    category = c.execute("SELECT id,slug,name FROM categories WHERE id=?", (row["category_id"],)).fetchone()
    return {"id":row["id"],"name":row["name"],"price":float(row["price"]) if row["price"] else None,"category":dict(category),"imageUrl":f"{base_url.rstrip('/')}/media/{row['image_id']}/web" if row["image_id"] and base_url else (f"/media/{row['image_id']}/web" if row["image_id"] else None),"status":row["status"],"createdAt":row["created_at"],"updatedAt":row["updated_at"]}

def file_image(upload: UploadFile):
    content = upload.file.read(MAX_BYTES + 1)
    return process_image(content)

def process_image(content):
    if not content or len(content) > MAX_BYTES: raise HTTPException(413, "La imagen estÃ¡ vacÃ­a o supera el lÃ­mite de tamaÃ±o")
    try:
        image = Image.open(io.BytesIO(content)); fmt = (image.format or "").upper()
        if fmt not in {"JPEG","PNG","WEBP"}: raise HTTPException(415,"Formato no permitido. UsÃ¡ JPG, PNG o WEBP")
        if image.width * image.height > 50_000_000: raise HTTPException(413,"La imagen tiene demasiados pÃ­xeles")
        image = ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, OSError): raise HTTPException(415,"El archivo no es una imagen vÃ¡lida")
    digest = hashlib.sha256(content).hexdigest()
    ident = digest
    ext={"JPEG":"jpg","PNG":"png","WEBP":"webp"}[fmt]
    original = f"{ident}/original.{ext}"
    web = f"{ident}/web.webp"
    thumb = f"{ident}/thumb.webp"
    processed={}
    processed[original]=(content, f"image/{'jpeg' if ext=='jpg' else ext}")
    for path, size in ((web,(1600,1600)),(thumb,(360,360))):
        im = image.copy(); im.thumbnail(size, Image.Resampling.LANCZOS); out=io.BytesIO(); im.save(out,"WEBP",quality=84,method=5); processed[path]=(out.getvalue(),"image/webp")
    for key,(data,mime) in processed.items(): storage_put(key,data,mime)
    return {"id":ident,"digest":digest,"original":original,"web":web,"thumb":thumb}

def finalize_upload(key):
    if not key.startswith("incoming/") or ".." in key:
        raise HTTPException(422,"Referencia de carga invÃ¡lida")
    content=storage_get(key)
    if len(content)>MAX_BYTES: raise HTTPException(413,"La imagen supera el tamaÃ±o permitido")
    result=process_image(content)
    storage_delete(key)
    return result

def storage_headers(mime=None):
    h={"Authorization":f"Bearer {SUPABASE_SERVICE_ROLE_KEY}","apikey":SUPABASE_SERVICE_ROLE_KEY}
    if mime: h["Content-Type"]=mime
    return h

def storage_put(key,data,mime):
    url=f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{key}"
    r=requests.put(url,data=data,headers={**storage_headers(mime),"x-upsert":"true"},timeout=30)
    if r.status_code not in (200,201): raise HTTPException(502,"No se pudo guardar la fotografÃ­a en el almacenamiento")

def storage_get(key):
    r=requests.get(f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{key}",headers=storage_headers(),timeout=25)
    if r.status_code!=200: raise HTTPException(502,"No se pudo recuperar la fotografÃ­a")
    return r.content

def storage_delete(key):
    r=requests.delete(f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}",json={"prefixes":[key]},headers=storage_headers(),timeout=20)
    if r.status_code not in (200,204): raise HTTPException(502,"No se pudo eliminar el archivo almacenado")

def build_backup():
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,"w",zipfile.ZIP_DEFLATED) as z:
        with db() as c:
            categories=[dict(r) for r in c.execute("SELECT * FROM categories ORDER BY position")]
            products=[dict(r) for r in c.execute("SELECT * FROM products ORDER BY created_at")]
            images=[dict(r) for r in c.execute("SELECT * FROM images")]
            history=[dict(r) for r in c.execute("SELECT * FROM history ORDER BY id")]
        total=0
        for image in images:
            for variant in ("original","web","thumb"):
                key=image[variant]; data=storage_get(key); total+=len(data)
                if total>280*1024*1024: raise HTTPException(413,"El respaldo integral supera el lÃ­mite seguro de 280 MB")
                z.writestr("objects/"+key,data)
        payload={"format":"catalog-backup-v2","categories":categories,"products":products,"images":images,"history":history}
        z.writestr("catalog.json",json.dumps(payload,ensure_ascii=False,default=str,separators=(",",":")))
    stream.seek(0)
    return stream

@app.post("/api/admin/images/upload-ticket")
async def upload_ticket(request:Request):
    require_admin(request)
    body=await request.json(); mime=str(body.get("type", "")); purpose=body.get("purpose")
    ext={"image/jpeg":"jpg","image/png":"png","image/webp":"webp"}.get(mime)
    if purpose=="backup":
        if mime!="application/zip" or int(body.get("size",0))<=0 or int(body.get("size",0))>300*1024*1024: raise HTTPException(422,"Respaldo ZIP no vÃ¡lido o supera 300 MB")
        key=f"incoming/backups/{uuid.uuid4().hex}.zip"
    else:
        if not ext or int(body.get("size",0))<=0 or int(body.get("size",0))>MAX_BYTES: raise HTTPException(422,"Archivo no vÃ¡lido o fuera del lÃ­mite")
        key=f"incoming/{uuid.uuid4().hex}.{ext}"
    url=f"{SUPABASE_URL}/storage/v1/object/upload/sign/{SUPABASE_BUCKET}/{key}"
    r=requests.post(url,headers={**storage_headers(),"x-upsert":"false"},timeout=15)
    if r.status_code not in (200,201): raise HTTPException(502,"No se pudo iniciar la carga segura")
    signed=r.json(); signed_url=signed.get("url") or signed.get("signedURL")
    if not signed_url: raise HTTPException(502,"El almacenamiento no devolviÃ³ URL de carga")
    if signed_url.startswith("/"): signed_url=SUPABASE_URL+"/storage/v1"+signed_url
    project_ref=urlsplit(SUPABASE_URL).hostname.split(".")[0]
    tus_host=f"https://{project_ref}.storage.supabase.co"
    return {"key":key,"uploadUrl":signed_url,"token":signed.get("token"),"tusEndpoint":tus_host+"/storage/v1/upload/resumable","bucket":SUPABASE_BUCKET}

@app.post("/api/admin/images/check")
async def check_images(request:Request):
    require_admin(request); body=await request.json(); digests=body.get("digests",[])
    if not isinstance(digests,list) or len(digests)>250: raise HTTPException(422,"Lote de hashes invÃ¡lido")
    digests=[str(x) for x in digests if len(str(x))==64 and all(ch in "0123456789abcdef" for ch in str(x).lower())]
    if not digests:return {"duplicates":[]}
    with db() as c:
        rows=c.execute("SELECT digest FROM images WHERE digest IN ("+",".join("?" for _ in digests)+")",digests).fetchall()
        return {"duplicates":[r["digest"] for r in rows]}

@app.post("/api/admin/restore")
async def restore_backup(request:Request):
    require_admin(request)
    body=await request.json()
    if body.get("confirm")!="RESTAURAR CATÃLOGO": raise HTTPException(422,"La confirmaciÃ³n no coincide")
    key=str(body.get("key",""))
    if not key.startswith("incoming/backups/") or ".." in key: raise HTTPException(422,"Referencia de respaldo invÃ¡lida")
    raw=storage_get(key)
    if len(raw)>300*1024*1024: raise HTTPException(413,"El respaldo supera 300 MB")
    image_assets={}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.testzip(): raise ValueError("ZIP daÃ±ado")
            if len(z.infolist())>300001 or sum(x.file_size for x in z.infolist())>700*1024*1024: raise ValueError("El contenido expandido supera el lÃ­mite")
            payload=json.loads(z.read("catalog.json"))
            if payload.get("format")!="catalog-backup-v2": raise ValueError("Formato no compatible")
            categories=payload["categories"]; products=payload["products"]; images=payload["images"]; history=payload.get("history",[])
            if not all(isinstance(v,list) for v in (categories,products,images,history)): raise ValueError("Estructura invÃ¡lida")
            if len(products)>100000 or len(images)>100000 or len(categories)>1000: raise ValueError("LÃ­mites del respaldo excedidos")
            cat_ids={c["id"] for c in categories}; img_ids={i["id"] for i in images}; prod_ids=set()
            if len(cat_ids)!=len(categories) or len(img_ids)!=len(images): raise ValueError("IDs de categorÃ­as o imÃ¡genes duplicados")
            for product in products:
                ident=str(uuid.UUID(product["id"]))
                if ident in prod_ids or product["category_id"] not in cat_ids or product["status"] not in STATES: raise ValueError("Producto duplicado o invÃ¡lido")
                if product.get("image_id") and product["image_id"] not in img_ids: raise ValueError("Imagen de producto faltante")
                if product["status"]=="published" and (not product["name"] or not product["price"] or not product.get("image_id") or Decimal(str(product["price"]))<=0): raise ValueError("Hay publicados incompletos")
                prod_ids.add(ident)
            for image in images:
                if image["id"]!=image["digest"] or len(image["digest"])!=64: raise ValueError("ID/hash de imagen no coincide")
                original=z.read("objects/"+image["original"])
                if hashlib.sha256(original).hexdigest()!=image["digest"]: raise ValueError("El hash de una foto no coincide")
                for variant in ("original","web","thumb"):
                    if not __import__("re").fullmatch(r"[0-9a-f]{64}/(?:original\.(?:jpg|png|webp)|web\.webp|thumb\.webp)",image[variant]): raise ValueError("Ruta de imagen invÃ¡lida")
                    data=z.read("objects/"+image[variant]); Image.open(io.BytesIO(data)).verify(); image_assets[image[variant]]=data
    except HTTPException: raise
    except Exception as exc: raise HTTPException(422,"Respaldo invÃ¡lido, incompleto o daÃ±ado") from exc
    old=[]
    for image in images:
        for variant in ("original","web","thumb"):
            object_key=image[variant]; data=image_assets[object_key]
            mime="image/webp" if variant!="original" else ("image/jpeg" if object_key.lower().endswith(".jpg") else "image/png" if object_key.lower().endswith(".png") else "image/webp")
            storage_put(object_key,data,mime)
    with db() as c:
        old=[r["original"] for r in c.execute("SELECT original FROM images")]+[r["web"] for r in c.execute("SELECT web FROM images")]+[r["thumb"] for r in c.execute("SELECT thumb FROM images")]
        c.execute("DELETE FROM history"); c.execute("DELETE FROM products"); c.execute("DELETE FROM images"); c.execute("DELETE FROM categories")
        for r in categories: c.execute("INSERT INTO categories(id,slug,name,position) VALUES(?,?,?,?)",(r["id"],r["slug"],r["name"],r["position"]))
        for r in images: c.execute("INSERT INTO images(id,digest,original,web,thumb) VALUES(?,?,?,?,?)",(r["id"],r["digest"],r["original"],r["web"],r["thumb"]))
        for r in products: c.execute("INSERT INTO products(id,name,price,category_id,image_id,status,position,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",(r["id"],r["name"],r["price"],r["category_id"],r.get("image_id"),r["status"],r["position"],r["created_at"],r["updated_at"]))
        for r in history: c.execute("INSERT INTO history(product_id,action,at,snapshot) VALUES(?,?,?,%s::jsonb)",(r["product_id"],r["action"],r["at"],json.dumps(r["snapshot"])))
    keep={i[v] for i in images for v in ("original","web","thumb")}
    for old_key in old:
        if old_key not in keep:
            try: storage_delete(old_key)
            except HTTPException: pass
    storage_delete(key)
    return {"ok":True,"products":len(products),"images":len(images)}

def resolve_image(upload, image_key):
    if upload and upload.filename: return file_image(upload)
    if image_key: return finalize_upload(image_key)
    return None

def add_history(c, row, action):
    c.execute("INSERT INTO history(product_id,action,at,snapshot) VALUES(?,?,?,%s::jsonb)", (row["id"],action,now(),json.dumps(dict(row),ensure_ascii=False,default=str)))

@app.get("/api/public/categories")
def public_categories():
    with db() as c:
        rows=c.execute('SELECT c.id,c.slug,c.name,COUNT(p.id) AS "productCount" FROM categories c LEFT JOIN products p ON p.category_id=c.id AND p.status=\'published\' GROUP BY c.id ORDER BY c.position').fetchall()
        return {"items":[dict(r) for r in rows]}

@app.get("/api/public/products")
def public_products(request:Request, category: str|None=None, page:int=1, limit:int=24):
    page=max(1,page); limit=min(100,max(1,limit)); where="p.status='published'"; args=[]
    with db() as c:
        if category:
            where += " AND c.slug=?"; args.append(category.lower())
        total=c.execute(f"SELECT COUNT(*) AS n FROM products p JOIN categories c ON c.id=p.category_id WHERE {where}",args).fetchone()["n"]
        rows=c.execute(f"SELECT p.* FROM products p JOIN categories c ON c.id=p.category_id WHERE {where} ORDER BY c.position,p.position,p.created_at DESC LIMIT ? OFFSET ?",args+[limit,(page-1)*limit]).fetchall()
        return {"items":[public_row(c,r,str(request.base_url).rstrip("/")) for r in rows],"page":page,"limit":limit,"total":total,"pages":(total+limit-1)//limit}

@app.get("/api/public/products/{product_id}")
def public_product(product_id:str,request:Request):
    with db() as c:
        row=c.execute("SELECT * FROM products WHERE id=? AND status='published'",(product_id,)).fetchone()
        if not row: raise HTTPException(404,"Producto no encontrado")
        return public_row(c,row,str(request.base_url).rstrip("/"))

@app.get("/media/{image_id}/{variant}")
def media(image_id:str,variant:str):
    if variant not in {"web","thumb"}: raise HTTPException(404)
    with db() as c:
        row=c.execute("SELECT i.* FROM images i JOIN products p ON p.image_id=i.id WHERE i.id=? AND p.status='published'",(image_id,)).fetchone()
        if not row: raise HTTPException(404)
        data=storage_get(row[variant])
        from fastapi.responses import Response
        return Response(data,media_type="image/webp",headers={"Cache-Control":"public, max-age=31536000, s-maxage=31536000, immutable"})

@app.post("/api/admin/login")
async def login(request:Request):
    try: body=await request.json(); supplied=str(body.get("password",""))
    except Exception: raise HTTPException(400,"EnviÃ¡ {password} como JSON")
    ip=request.client.host if request.client else "unknown"
    ip_hash=hashlib.sha256((SECRET+ip).encode()).hexdigest()
    tick=time.time()
    with db() as c:
        row=c.execute("SELECT attempts,window_start,blocked_until FROM login_attempts WHERE ip_hash=? FOR UPDATE",(ip_hash,)).fetchone()
        if row and row["blocked_until"]>tick: raise HTTPException(429,"Demasiados intentos. ProbÃ¡ mÃ¡s tarde.")
        attempts=0 if not row or tick-row["window_start"]>900 else row["attempts"]
        window=tick if not row or tick-row["window_start"]>900 else row["window_start"]
    # Password stays in server environment; constant-time comparison limits timing leakage.
    if not secrets.compare_digest(supplied.encode(),PASSWORD.encode()):
        attempts+=1; blocked=tick+900 if attempts>=5 else 0
        with db() as c:
            c.execute("INSERT INTO login_attempts(ip_hash,attempts,window_start,blocked_until) VALUES(?,?,?,?) ON CONFLICT(ip_hash) DO UPDATE SET attempts=excluded.attempts,window_start=excluded.window_start,blocked_until=excluded.blocked_until",(ip_hash,attempts,window,blocked))
        raise HTTPException(401,"ContraseÃ±a incorrecta")
    with db() as c: c.execute("DELETE FROM login_attempts WHERE ip_hash=?",(ip_hash,))
    request.session.clear(); request.session["admin"]=True
    return {"ok":True}

@app.post("/api/admin/logout")
def logout(request:Request): request.session.clear(); return {"ok":True}

@app.get("/api/admin/session")
def session(request:Request): require_admin(request); return {"ok":True}

@app.get("/api/admin/categories")
def admin_categories(request:Request):
    require_admin(request)
    with db() as c: return {"items":[dict(r) for r in c.execute("SELECT * FROM categories ORDER BY position")]}

@app.post("/api/admin/categories")
async def add_category(request:Request):
    require_admin(request); body=await request.json()
    slug=str(body.get("slug","")).strip().lower(); name=str(body.get("name","")).strip()
    if not slug or not slug.replace("-","").isalnum() or not name: raise HTTPException(422,"IndicÃ¡ un nombre y un identificador simple para la categorÃ­a")
    with db() as c:
        if c.execute("SELECT 1 FROM categories WHERE slug=?",(slug,)).fetchone(): raise HTTPException(409,"Ya existe esa categorÃ­a")
        c.execute("INSERT INTO categories(id,slug,name,position) VALUES(?,?,?,COALESCE((SELECT MAX(position)+1 FROM categories),0))",(slug,slug,name))
        return {"id":slug,"slug":slug,"name":name}

@app.post("/api/admin/products/reorder")
async def reorder(request:Request):
    require_admin(request); body=await request.json(); ids=body.get("ids",[])
    if not isinstance(ids,list) or len(ids)>500: raise HTTPException(422,"Lista de orden invÃ¡lida")
    with db() as c:
        for position,ident in enumerate(ids):
            c.execute("UPDATE products SET position=?,updated_at=? WHERE id=?",(position,now(),ident))
        return {"ok":True,"affected":len(ids)}

@app.get("/api/admin/summary")
def summary(request:Request):
    require_admin(request)
    with db() as c:
        cats=[dict(r) for r in c.execute("SELECT c.id,c.slug,c.name,COUNT(p.id) AS count FROM categories c LEFT JOIN products p ON p.category_id=c.id GROUP BY c.id ORDER BY c.position")]
        status={r["status"]:r["n"] for r in c.execute("SELECT status,COUNT(*) n FROM products GROUP BY status")}
        incomplete=c.execute("SELECT COUNT(*) AS n FROM products WHERE name='' OR price IS NULL OR image_id IS NULL").fetchone()["n"]
        return {"categories":cats,"total":sum(x["count"] for x in cats),"incomplete":incomplete,"published":status.get("published",0),"unpublished":status.get("unpublished",0),"draft":status.get("draft",0),"pending":status.get("pending",0)}

@app.get("/api/admin/products")
def admin_products(request:Request,q:str="",category:str|None=None,status:str|None=None,sort:str="manual",page:int=1,limit:int=100):
    require_admin(request); page=max(page,1); limit=min(max(limit,1),250)
    order={"manual":"p.position,p.created_at DESC","name":"p.name COLLATE NOCASE","price_asc":"p.price ASC","price_desc":"p.price DESC","created":"p.created_at DESC","updated":"p.updated_at DESC"}.get(sort)
    if not order: raise HTTPException(422,"Orden invÃ¡lido")
    where=[]; args=[]
    if q.strip(): where.append("p.name ILIKE ? ESCAPE '\\'"); args.append("%"+q.strip().replace("%","\\%").replace("_","\\_")+"%")
    if category: where.append("c.slug=?"); args.append(category.lower())
    if status:
        if status not in STATES: raise HTTPException(422,"Estado invÃ¡lido")
        where.append("p.status=?"); args.append(status)
    clause=" WHERE "+" AND ".join(where) if where else ""
    with db() as c:
        total=c.execute("SELECT COUNT(*) AS n FROM products p JOIN categories c ON c.id=p.category_id"+clause,args).fetchone()["n"]
        rows=c.execute("SELECT p.*,c.slug category_slug,c.name category_name,i.thumb FROM products p JOIN categories c ON c.id=p.category_id LEFT JOIN images i ON i.id=p.image_id"+clause+f" ORDER BY {order} LIMIT ? OFFSET ?",args+[limit,(page-1)*limit]).fetchall()
        items=[]
        for r in rows:
            d={k:r[k] for k in ("id","name","price","category_id","image_id","status","position","created_at","updated_at")}; d["price"]=float(d["price"]) if d["price"] else None; d["imageUrl"]=f"/api/admin/images/{d['image_id']}" if d["image_id"] else None; d["category"]={"id":d["category_id"],"slug":r["category_slug"],"name":r["category_name"]}; items.append(d)
        return {"items":items,"page":page,"limit":limit,"total":total,"pages":(total+limit-1)//limit}

@app.get("/api/admin/images/{image_id}")
def admin_image(image_id:str,request:Request):
    require_admin(request)
    with db() as c:
        r=c.execute("SELECT thumb FROM images WHERE id=?",(image_id,)).fetchone()
        if not r: raise HTTPException(404)
        from fastapi.responses import Response
        return Response(storage_get(r["thumb"]),media_type="image/webp",headers={"Cache-Control":"private, no-store"})

def clean_status(status, complete):
    if status not in STATES: raise HTTPException(422,"Estado invÃ¡lido")
    if status=="published" and not complete: raise HTTPException(422,"CompletÃ¡ nombre, precio, categorÃ­a y fotografÃ­a antes de publicar")
    return status

@app.post("/api/admin/products")
async def create_product(request:Request,name:str=Form(""),price:str=Form(""),category_id:str=Form(...),status:str=Form("draft"),image:UploadFile|None=File(None),image_key:str|None=Form(None)):
    require_admin(request)
    name=name.strip(); price=price.strip()
    try: amount=Decimal(price.replace(",",".")) if price else None
    except InvalidOperation: raise HTTPException(422,"El precio debe ser numÃ©rico")
    if amount is not None and (not amount.is_finite() or amount<=0): raise HTTPException(422,"El precio debe ser mayor que cero")
    if amount is not None and amount.as_tuple().exponent < -2: raise HTTPException(422,"El precio admite como mÃ¡ximo dos decimales")
    if amount is not None and amount>Decimal("999999999999.99"): raise HTTPException(422,"El precio supera el mÃ¡ximo permitido")
    if status not in STATES: raise HTTPException(422,"Estado invÃ¡lido")
    with db() as c:
        cat=resolve_category(c,category_id)
        if status=="published" and not (name and amount and (image_key or (image and image.filename))): raise HTTPException(422,"CompletÃ¡ nombre, precio y fotografÃ­a antes de publicar")
        img=resolve_image(image,image_key)
        if img: c.execute("INSERT OR IGNORE INTO images VALUES(?,?,?,?,?)",(img["id"],img["digest"],img["original"],img["web"],img["thumb"]))
        complete=bool(name and amount and img)
        state=clean_status(status,complete)
        ident=str(uuid.uuid4()); stamp=now()
        c.execute("INSERT INTO products(id,name,price,category_id,image_id,status,position,created_at,updated_at) VALUES(?,?,?,?,?,?,COALESCE((SELECT MAX(position)+1 FROM products WHERE category_id=?),0),?,?)",(ident,name,str(amount) if amount else None,cat,img["id"] if img else None,state,cat,stamp,stamp))
        row=c.execute("SELECT * FROM products WHERE id=?",(ident,)).fetchone(); add_history(c,row,"created")
        return public_row(c,row)

@app.patch("/api/admin/products/{product_id}")
async def update_product(product_id:str,request:Request,name:str|None=Form(None),price:str|None=Form(None),category_id_value:str|None=Form(None,alias="category_id"),status:str|None=Form(None),image:UploadFile|None=File(None),image_key:str|None=Form(None)):
    require_admin(request)
    with db() as c:
        row=c.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone()
        if not row: raise HTTPException(404,"Producto no encontrado")
        nm=row["name"] if name is None else name.strip()
        pr=str(row["price"]) if price is None and row["price"] is not None else ("" if price is None else price.strip())
        try: amount=Decimal(pr.replace(",",".")) if pr else None
        except InvalidOperation: raise HTTPException(422,"El precio debe ser numÃ©rico")
        if amount is not None and (not amount.is_finite() or amount<=0): raise HTTPException(422,"El precio debe ser mayor que cero")
        if amount is not None and amount.as_tuple().exponent < -2: raise HTTPException(422,"El precio admite como mÃ¡ximo dos decimales")
        if amount is not None and amount>Decimal("999999999999.99"): raise HTTPException(422,"El precio supera el mÃ¡ximo permitido")
        cat=resolve_category(c,category_id_value) if category_id_value else row["category_id"]
        img=resolve_image(image,image_key)
        if img: c.execute("INSERT OR IGNORE INTO images VALUES(?,?,?,?,?)",(img["id"],img["digest"],img["original"],img["web"],img["thumb"]))
        image_id=img["id"] if img else row["image_id"]
        st=status or row["status"]; st=clean_status(st,bool(nm and amount and image_id))
        c.execute("UPDATE products SET name=?,price=?,category_id=?,image_id=?,status=?,updated_at=? WHERE id=?",(nm,str(amount) if amount else None,cat,image_id,st,now(),product_id))
        updated=c.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone(); add_history(c,updated,"updated")
        if row["image_id"] and row["image_id"]!=image_id and not c.execute("SELECT 1 FROM products WHERE image_id=?",(row["image_id"],)).fetchone():
            old=c.execute("SELECT * FROM images WHERE id=?",(row["image_id"],)).fetchone()
            if old:
                for variant in ("original","web","thumb"): storage_delete(old[variant])
                c.execute("DELETE FROM images WHERE id=?",(row["image_id"],))
        return public_row(c,updated)

def delete_one(c, ident):
    row=c.execute("SELECT * FROM products WHERE id=?",(ident,)).fetchone()
    if not row: return False
    image_id=row["image_id"]; add_history(c,row,"deleted"); c.execute("DELETE FROM products WHERE id=?",(ident,))
    if image_id and not c.execute("SELECT 1 FROM products WHERE image_id=?",(image_id,)).fetchone():
        img=c.execute("SELECT * FROM images WHERE id=?",(image_id,)).fetchone()
        if img:
            # Keep storage deletion after the last-reference check; inaccessible orphan cleanup is safe to retry.
            for key in ("original","web","thumb"): storage_delete(img[key])
            c.execute("DELETE FROM images WHERE id=?",(image_id,))
    return True

@app.delete("/api/admin/products/{product_id}")
def delete_product(product_id:str,request:Request):
    require_admin(request)
    with db() as c:
        if not delete_one(c,product_id): raise HTTPException(404,"Producto no encontrado")
        return {"ok":True}

@app.post("/api/admin/products/{product_id}/duplicate")
def duplicate_product(product_id:str,request:Request):
    require_admin(request)
    with db() as c:
        r=c.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone()
        if not r: raise HTTPException(404)
        ident=str(uuid.uuid4()); stamp=now()
        c.execute("INSERT INTO products(id,name,price,category_id,image_id,status,position,created_at,updated_at) VALUES(?,?,?,?,?,'draft',COALESCE((SELECT MAX(position)+1 FROM products WHERE category_id=?),0),?,?)",(ident,(r["name"]+" (copia)").strip(),r["price"],r["category_id"],r["image_id"],r["category_id"],stamp,stamp))
        new=c.execute("SELECT * FROM products WHERE id=?",(ident,)).fetchone(); add_history(c,new,"duplicated"); return public_row(c,new)

@app.post("/api/admin/products/bulk")
async def bulk(request:Request):
    require_admin(request); body=await request.json(); ids=list(dict.fromkeys(body.get("ids",[]))); action=body.get("action")
    if not ids: raise HTTPException(422,"SeleccionÃ¡ productos")
    if len(ids)>500: raise HTTPException(413,"MÃ¡ximo 500 productos por operaciÃ³n")
    with db() as c:
        rows=c.execute("SELECT * FROM products WHERE id IN ("+",".join("?" for _ in ids)+")",ids).fetchall()
        if action=="delete":
            for r in rows: delete_one(c,r["id"])
        elif action=="category":
            cat=resolve_category(c,str(body.get("value","")))
            for r in rows: add_history(c,r,"category_changed")
            c.execute("UPDATE products SET category_id=?,updated_at=? WHERE id IN ("+",".join("?" for _ in ids)+")",[cat,now()]+ids)
        elif action in {"publish","unpublish"}:
            for r in rows:
                st="published" if action=="publish" else "unpublished"
                if st=="published" and not (r["name"] and r["price"] and r["image_id"]): raise HTTPException(422,f"CompletÃ¡ el producto {r['name'] or r['id']} antes de publicar")
                add_history(c,r,"status_changed")
                c.execute("UPDATE products SET status=?,updated_at=? WHERE id=?",(st,now(),r["id"]))
        else: raise HTTPException(422,"AcciÃ³n masiva no vÃ¡lida")
        return {"ok":True,"affected":len(rows)}

@app.get("/api/admin/export")
def export_products(request:Request,category:str|None=None):
    require_admin(request)
    with db() as c:
        rows=c.execute("SELECT p.*,c.slug category_slug,c.name category_name,i.digest FROM products p JOIN categories c ON c.id=p.category_id LEFT JOIN images i ON i.id=p.image_id"+(" WHERE c.slug=?" if category else "")+" ORDER BY c.position,p.position",[category] if category else []).fetchall()
        items=[]
        for r in rows:
            x=public_row(c,r); x["imageDigest"]=r["digest"]; items.append(x)
        return {"version":1,"categories":[dict(r) for r in c.execute("SELECT slug,name FROM categories ORDER BY position")],"items":items}

@app.post("/api/admin/import")
async def import_json(request:Request,file:UploadFile=File(...)):
    require_admin(request)
    try: data=json.loads((await file.read(15*1024*1024)).decode("utf-8")); items=data["items"]
    except Exception: raise HTTPException(422,"El JSON debe incluir items[]")
    if not isinstance(items,list) or len(items)>5000: raise HTTPException(422,"Lista de productos invÃ¡lida (mÃ¡ximo 5000)")
    # Validate the entire payload before writing any rows.
    validated=[]
    with db() as c:
        for x in items:
            try:
                nm=str(x["name"]).strip(); amt=Decimal(str(x["price"])); cat=resolve_category(c,str(x["category"].get("slug") if isinstance(x["category"],dict) else x["category"])); ident=str(uuid.UUID(str(x["id"])))
                if not nm or not amt.is_finite() or amt<=0 or amt>Decimal("999999999999.99") or amt.as_tuple().exponent < -2: raise ValueError()
            except Exception: raise HTTPException(422,"Hay productos con ID, nombre, precio o categorÃ­a invÃ¡lidos")
            validated.append((ident,nm,str(amt),cat))
        if len({x[0] for x in validated})<len(validated): raise HTTPException(422,"El archivo contiene IDs repetidos")
        existing={r["id"] for r in c.execute("SELECT id FROM products")}
        if any(x[0] in existing for x in validated): raise HTTPException(409,"Hay IDs ya existentes; la importaciÃ³n se cancelÃ³ sin cambios")
        for ident,nm,price,cat in validated:
            stamp=now(); c.execute("INSERT INTO products(id,name,price,category_id,status,created_at,updated_at) VALUES(?,?,?,?,'pending',?,?)",(ident,nm,price,cat,stamp,stamp))
    return {"ok":True,"imported":len(validated),"note":"Se importaron como pendientes; vinculÃ¡ sus fotografÃ­as desde el administrador."}

@app.get("/api/admin/backup")
def backup(request:Request):
    require_admin(request)
    stream=build_backup()
    def chunks():
        stream.seek(0)
        while chunk:=stream.read(1024*1024): yield chunk
    return StreamingResponse(chunks(),media_type="application/zip",headers={"Content-Disposition":"attachment; filename=catalog-backup.zip","Cache-Control":"private, no-store"})

@app.get("/api/admin/products/{product_id}/history")
def product_history(product_id:str,request:Request):
    require_admin(request)
    with db() as c:
        rows=c.execute("SELECT action,at,snapshot FROM history WHERE product_id=? ORDER BY id DESC LIMIT 100",(product_id,)).fetchall()
        return {"items":[dict(r) for r in rows]}

@app.get("/api/cron/full-backup")
def scheduled_full_backup(request:Request):
    if not CRON_SECRET or request.headers.get("authorization")!=f"Bearer {CRON_SECRET}":
        raise HTTPException(401,"No autorizado")
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key=f"scheduled-backups/catalog-{stamp}.zip"
    stream=build_backup(); data=stream.getvalue()
    r=requests.put(f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{key}",data=data,headers={**storage_headers("application/zip"),"x-upsert":"false"},timeout=(15,180))
    if r.status_code not in (200,201): raise HTTPException(502,"No se pudo guardar el respaldo automÃ¡tico")
    listed=requests.post(f"{SUPABASE_URL}/storage/v1/object/list/{SUPABASE_BUCKET}",json={"prefix":"scheduled-backups/","limit":100,"sortBy":{"column":"name","order":"desc"}},headers=storage_headers("application/json"),timeout=30)
    if listed.status_code==200:
        names=sorted(["scheduled-backups/"+str(x["name"]) for x in listed.json() if isinstance(x,dict) and str(x.get("name","")).endswith(".zip")],reverse=True)
        for old in names[7:]:
            try: storage_delete(old)
            except HTTPException: pass
    return {"ok":True,"key":key,"bytes":len(data),"retention":7}

@app.get("/",response_class=HTMLResponse)
def home(): return HTML

HTML = r'''<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>CatÃ¡logo Â· AdministraciÃ³n</title><style>
:root{font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;color:#1c2524;background:#f5f6f3;font-synthesis:none}*{box-sizing:border-box}body{margin:0}button,input,select{font:inherit}button{cursor:pointer;border:0;border-radius:9px;padding:10px 14px;background:#215e4a;color:white;font-weight:650}button:hover{background:#174634}button.secondary{background:#e7ebe7;color:#24312d}button.danger{background:#a53535}.shell{max-width:1440px;margin:auto;padding:26px}.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}.brand{font-size:22px;font-weight:750;letter-spacing:-.5px}.muted{color:#728079;font-size:13px}.actions{display:flex;gap:9px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:22px}.stat,.panel{background:white;border:1px solid #e6e9e4;border-radius:14px;padding:17px}.stat b{display:block;font-size:25px;margin-top:6px}.layout{display:grid;grid-template-columns:220px 1fr;gap:18px}.side{background:white;border:1px solid #e6e9e4;border-radius:14px;padding:12px;height:max-content}.nav{display:flex;justify-content:space-between;width:100%;background:none;color:#33413b;text-align:left;margin:3px 0}.nav.active{background:#e9f2ec;color:#14543c}.main{min-width:0}.toolbar{display:flex;gap:9px;align-items:center;flex-wrap:wrap;margin-bottom:14px}.toolbar input{flex:1;min-width:170px}.field{border:1px solid #d9dfd9;border-radius:9px;padding:10px 12px;background:#fff}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(185px,1fr));gap:13px}.card{border:1px solid #e4e8e3;border-radius:12px;background:white;overflow:hidden}.card img{width:100%;height:190px;object-fit:contain;background:#f2f3f0}.cardbody{padding:12px}.cardtitle{font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.price{font-size:15px;margin:5px 0}.badge{font-size:11px;border-radius:99px;padding:4px 8px;background:#edf0ee;color:#53605a}.cardfoot{display:flex;justify-content:space-between;align-items:center;margin-top:10px}.list{width:100%;border-collapse:collapse;background:white;border-radius:12px;overflow:hidden}.list th,.list td{text-align:left;padding:10px;border-bottom:1px solid #edf0ed;font-size:14px}.list img{width:48px;height:48px;object-fit:contain;background:#f3f4f2;border-radius:7px}.drop{border:1px dashed #aab7ac;border-radius:12px;text-align:center;padding:18px;background:#f9faf8}.drop.over{background:#e6f3e9}.review{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;margin:14px 0}.reviewitem{background:#fff;border:1px solid #e2e7e1;padding:10px;border-radius:11px}.reviewitem img{width:100%;height:130px;object-fit:contain}.reviewitem input,.reviewitem select{width:100%;margin:5px 0}.modal{position:fixed;inset:0;background:#16201c80;display:grid;place-items:center;padding:15px;z-index:3}.dialog{background:white;padding:22px;border-radius:15px;width:min(560px,100%);max-height:94vh;overflow:auto}.dialog h2{margin-top:0}.formrow{display:grid;gap:6px;margin:11px 0}.formrow input,.formrow select{width:100%}.preview{height:200px;width:100%;object-fit:contain;background:#f1f3f0;border-radius:10px}.hidden{display:none!important}.empty{text-align:center;padding:50px 15px;color:#708079}.notice{padding:10px 13px;background:#f2f3ef;border-radius:9px;margin:10px 0}.selection{display:flex;gap:8px;align-items:center}.pager{display:flex;justify-content:center;gap:10px;padding:18px}.login{max-width:400px;margin:12vh auto}.toast{position:fixed;bottom:18px;right:18px;padding:12px 17px;border-radius:10px;background:#183e30;color:white;z-index:5}@media(max-width:760px){.shell{padding:14px}.stats{grid-template-columns:repeat(2,1fr)}.layout{grid-template-columns:1fr}.side{display:flex;overflow:auto}.nav{white-space:nowrap;width:auto;gap:12px}.top{align-items:flex-start;gap:12px}.brand{font-size:19px}.actions{flex-wrap:wrap;justify-content:end}.list th:nth-child(4),.list td:nth-child(4){display:none}}
</style></head><body><div id="app" class="shell"></div><div id="overlay"></div><script>
let cats=[];const money=n=>n==null?'â€”':new Intl.NumberFormat('es-AR',{style:'currency',currency:'ARS',maximumFractionDigits:2}).format(n), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])), stateNames={draft:'Borrador',pending:'Pendiente',published:'Publicado',unpublished:'Despublicado'};
let S={category:null,mode:'grid',q:'',status:'',sort:'manual',page:1,selected:new Set(),items:[],summary:null};
async function api(url,opt={}){let r=await fetch(url,{credentials:'same-origin',...opt});if(r.status===401){showLogin();throw Error('IniciÃ¡ sesiÃ³n')}if(!r.ok){let j=await r.json().catch(()=>({}));throw Error(j.detail||'OcurriÃ³ un error')}return r.headers.get('content-type')?.includes('json')?r.json():r}
function toast(s){let x=document.createElement('div');x.className='toast';x.textContent=s;document.body.append(x);setTimeout(()=>x.remove(),2800)}
async function uploadTicket(file,purpose){return api('/api/admin/images/upload-ticket',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:file.name,type:file.type||'application/zip',size:file.size,purpose})})}
function tusTransfer(file,ticket,onprogress){return new Promise((resolve,reject)=>{if(!ticket.token||!ticket.tusEndpoint)return reject(Error('El almacenamiento no habilitÃ³ carga reanudable'));let meta=[['bucketName',ticket.bucket],['objectName',ticket.key],['contentType',file.type||'application/octet-stream'],['cacheControl','3600']].map(([k,v])=>k+' '+btoa(unescape(encodeURIComponent(v)))).join(',');let location='',offset=0,chunk=6*1024*1024,attempts=0;function req(method,url,headers,body,done){let x=new XMLHttpRequest();x.open(method,url);Object.entries(headers).forEach(([k,v])=>x.setRequestHeader(k,v));x.onload=()=>done(null,x);x.onerror=()=>done(Error('Error de red durante la carga'));x.send(body||null)}function retry(){if(++attempts>5)return reject(Error('No se pudo reanudar la carga despuÃ©s de varios intentos'));req('HEAD',location,{'Tus-Resumable':'1.0.0'},null,(err,x)=>{if(err||x.status<200||x.status>=300)return setTimeout(retry,1000*attempts);offset=Number(x.getResponseHeader('Upload-Offset')||0);send()})}function send(){if(offset>=file.size)return resolve();let end=Math.min(offset+chunk,file.size),part=file.slice(offset,end),before=offset;let x=new XMLHttpRequest();x.open('PATCH',location);x.setRequestHeader('Tus-Resumable','1.0.0');x.setRequestHeader('Upload-Offset',String(offset));x.setRequestHeader('Content-Type','application/offset+octet-stream');x.upload.onprogress=e=>{if(e.lengthComputable&&onprogress)onprogress(Math.min(1,(before+e.loaded)/file.size))};x.onload=()=>{if(x.status>=200&&x.status<300){offset=Number(x.getResponseHeader('Upload-Offset')||end);attempts=0;if(onprogress)onprogress(Math.min(1,offset/file.size));send()}else if(x.status===409||x.status>=500){attempts=0;retry()}else reject(Error('FallÃ³ el tramo de carga ('+x.status+')'))};x.onerror=retry;x.send(part)}req('POST',ticket.tusEndpoint,{'Tus-Resumable':'1.0.0','Upload-Length':String(file.size),'Upload-Metadata':meta,'x-signature':ticket.token},null,(err,x)=>{if(err)return reject(err);if(x.status<200||x.status>=300)return reject(Error('No se pudo iniciar la carga reanudable ('+x.status+')'));location=x.getResponseHeader('Location');if(!location)return reject(Error('Storage no devolviÃ³ la URL TUS'));if(location.startsWith('/'))location=new URL(location,ticket.tusEndpoint).href;send()})})}
function transfer(file,ticket,onprogress){if(file.size>6*1024*1024&&ticket.tusEndpoint)return tusTransfer(file,ticket,onprogress);return new Promise((resolve,reject)=>{let xhr=new XMLHttpRequest(),url=ticket.uploadUrl;if(ticket.token&&!url.includes('token='))url+=(url.includes('?')?'&':'?')+'token='+encodeURIComponent(ticket.token);xhr.open('PUT',url);xhr.setRequestHeader('Content-Type',file.type||'application/zip');xhr.upload.onprogress=e=>{if(e.lengthComputable&&onprogress)onprogress(e.loaded/e.total)};xhr.onload=()=>xhr.status>=200&&xhr.status<300?resolve():reject(Error('FallÃ³ la carga directa ('+xhr.status+')'));xhr.onerror=()=>reject(Error('Error de red durante la carga'));xhr.send(file)})}
function showLogin(){document.getElementById('app').innerHTML=`<section class="panel login"><div class="brand">AdministraciÃ³n del catÃ¡logo</div><p class="muted">Acceso privado</p><form id="login"><label class="formrow">ContraseÃ±a<input class="field" type="password" name="password" required autofocus></label><button>Ingresar</button><p id="err" class="muted"></p></form></section>`;document.getElementById('login').onsubmit=async e=>{e.preventDefault();try{await api('/api/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:new FormData(e.target).get('password')})});render()}catch(x){document.getElementById('err').textContent=x.message}}}
async function render(){try{S.summary=await api('/api/admin/summary');cats=(await api('/api/admin/categories')).items.map(c=>[c.slug,c.name])}catch{return}document.getElementById('app').innerHTML=`<header class="top"><div><div class="brand">CatÃ¡logo</div><div class="muted">AdministraciÃ³n privada</div></div><div class="actions"><button class="secondary" id="bulkUpload">ï¼‹ Carga masiva</button><button id="add">ï¼‹ Producto</button></div></header><section class="stats">${[['Productos',S.summary.total],['Pendientes de completar',S.summary.incomplete],['Publicados',S.summary.published],['Sin publicar',S.summary.total-S.summary.published]].map(([a,b])=>`<div class="stat"><span class="muted">${a}</span><b>${b}</b></div>`).join('')}</section><div class="layout"><aside class="side"><button class="nav ${!S.category?'active':''}" data-cat="">Todo el catÃ¡logo <span>${S.summary.total}</span></button>${S.summary.categories.map(c=>`<button class="nav ${S.category===c.slug?'active':''}" data-cat="${c.slug}">${esc(c.name)} <span>${c.count}</span></button>`).join('')}<button class="nav" id="backup">Descargar respaldo</button><button class="nav" id="restore">Restaurar ZIP</button><button class="nav" id="export">Exportar JSON</button><button class="nav" id="logout">Cerrar sesiÃ³n</button></aside><main class="main"><div class="toolbar"><input id="search" class="field" placeholder="Buscar productosâ€¦" value="${esc(S.q)}"><select id="status" class="field"><option value="">Todos los estados</option>${Object.entries(stateNames).map(([k,v])=>`<option value="${k}" ${S.status===k?'selected':''}>${v}</option>`).join('')}</select><select id="sort" class="field">${[['manual','Orden manual'],['name','Nombre Aâ€“Z'],['price_asc','Precio menor'],['price_desc','Precio mayor'],['created','MÃ¡s recientes'],['updated','Ãšltima modificaciÃ³n']].map(([k,v])=>`<option value="${k}" ${S.sort===k?'selected':''}>${v}</option>`).join('')}</select><button class="secondary" id="grid">â–¦</button><button class="secondary" id="list">â˜·</button></div><div id="bulkbar"></div><div id="products"></div><div id="pager" class="pager"></div></main></div>`;
document.querySelectorAll('[data-cat]').forEach(b=>b.onclick=()=>{S.category=b.dataset.cat||null;S.page=1;load()});document.getElementById('add').onclick=()=>editor();document.getElementById('bulkUpload').onclick=bulkUpload;document.getElementById('search').oninput=e=>{S.q=e.target.value;S.page=1;load()};document.getElementById('status').onchange=e=>{S.status=e.target.value;load()};document.getElementById('sort').onchange=e=>{S.sort=e.target.value;load()};document.getElementById('grid').onclick=()=>{S.mode='grid';load()};document.getElementById('list').onclick=()=>{S.mode='list';load()};document.getElementById('logout').onclick=async()=>{await api('/api/admin/logout',{method:'POST'});showLogin()};document.getElementById('backup').onclick=()=>download('/api/admin/backup','catalogo-respaldo.zip');document.getElementById('restore').onclick=restoreDialog;document.getElementById('export').onclick=()=>download('/api/admin/export'+(S.category?'?category='+S.category:''),'catalogo.json');load()}
async function download(url,name){try{let r=await fetch(url,{credentials:'same-origin'});if(!r.ok)throw Error('No se pudo descargar');let a=document.createElement('a');a.href=URL.createObjectURL(await r.blob());a.download=name;a.click();URL.revokeObjectURL(a.href)}catch(e){toast(e.message)}}
function restoreDialog(){document.getElementById('overlay').innerHTML=`<div class="modal"><section class="dialog"><h2>Restaurar catÃ¡logo</h2><p>La restauraciÃ³n reemplaza productos, categorÃ­as, historial e imÃ¡genes actuales. ElegÃ­ un ZIP creado desde este administrador.</p><input id="restoreFile" type="file" accept=".zip,application/zip"><div id="restoreProgress" class="notice"></div><div class="actions"><button id="restoreGo" disabled>Validar y restaurar</button><button class="secondary" id="restoreCancel">Cancelar</button></div></section></div>`;let f=document.getElementById('restoreFile');f.onchange=()=>document.getElementById('restoreGo').disabled=!f.files.length;document.getElementById('restoreCancel').onclick=()=>document.getElementById('overlay').innerHTML='';document.getElementById('restoreGo').onclick=async()=>{let file=f.files[0];if(!file||!confirm('La restauraciÃ³n reemplazarÃ¡ el catÃ¡logo actual. Â¿Continuar?'))return;let b=document.getElementById('restoreGo'),p=document.getElementById('restoreProgress');b.disabled=true;try{p.textContent='Subiendo respaldoâ€¦';let t=await uploadTicket(file,'backup');await transfer(file,t,x=>p.textContent='Subiendo respaldo '+Math.round(x*100)+'%');let confirmText=prompt('EscribÃ­ RESTAURAR CATÃLOGO para confirmar el reemplazo completo');if(confirmText!=='RESTAURAR CATÃLOGO')throw Error('RestauraciÃ³n cancelada');p.textContent='Validando imÃ¡genes y reemplazando catÃ¡logoâ€¦';let result=await api('/api/admin/restore',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key:t.key,confirm:confirmText})});toast(`${result.products} productos restaurados`);document.getElementById('overlay').innerHTML='';render()}catch(e){p.textContent=e.message;b.disabled=false}}}
async function load(){try{let p=new URLSearchParams({q:S.q,status:S.status,sort:S.sort,page:S.page,limit:100});if(S.category)p.set('category',S.category);let d=await api('/api/admin/products?'+p);S.items=d.items;drawProducts(d)}catch(e){}}
function drawProducts(d){let host=document.getElementById('products');document.getElementById('bulkbar').innerHTML=S.selected.size?`<div class="panel selection">${S.selected.size} seleccionados <select class="field" id="bulkcat"><option value="">Cambiar categorÃ­aâ€¦</option>${cats.map(c=>`<option value="${c[0]}">${esc(c[1])}</option>`)}</select><button class="secondary" id="pub">Publicar</button><button class="secondary" id="unpub">Despublicar</button><button class="danger" id="delbulk">Eliminar</button><button class="secondary" id="clear">Limpiar</button></div>`:'';
if(!d.items.length){host.innerHTML='<div class="panel empty">No hay productos para mostrar.<br><button id="emptyadd" style="margin-top:14px">ï¼‹ Agregar producto</button></div>';document.getElementById('emptyadd').onclick=()=>editor();}
else if(S.mode==='grid')host.innerHTML=`<div class="grid">${d.items.map(card).join('')}</div>`;else host.innerHTML=`<table class="list"><thead><tr><th><input type="checkbox" id="all"></th><th>Foto</th><th>Producto</th><th>Categoría</th><th>Precio</th><th>Estado</th><th></th></tr></thead><tbody>${d.items.map(r=>`<tr><td><input type="checkbox" data-select="${r.id}" ${S.selected.has(r.id)?'checked':''}></td><td>${r.image_id?`<img src="${r.imageUrl}">`:''}</td><td><input class="field" data-qname="${r.id}" value="${esc(r.name)}"></td><td>${esc(r.category.name)}</td><td><input class="field" data-qprice="${r.id}" type="number" min="0.01" step="0.01" value="${r.price??''}"></td><td><span class="badge">${stateNames[r.status]}</span></td><td><button class="secondary" data-qsave="${r.id}">Guardar</button> <button class="secondary" data-edit="${r.id}">Editar</button></td></tr>`).join('')}</tbody></table>`;
document.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>editor(S.items.find(x=>x.id===b.dataset.edit)));document.querySelectorAll('[data-qsave]').forEach(b=>b.onclick=()=>quickSave(b.dataset.qsave));document.querySelectorAll('[data-select]').forEach(x=>x.onchange=()=>{x.checked?S.selected.add(x.dataset.select):S.selected.delete(x.dataset.select);drawProducts(d)});let all=document.getElementById('all');if(all)all.onchange=()=>{d.items.forEach(x=>all.checked?S.selected.add(x.id):S.selected.delete(x.id));drawProducts(d)};
if(S.mode==='grid')document.querySelectorAll('[data-cardselect]').forEach(x=>x.onchange=()=>{x.checked?S.selected.add(x.dataset.cardselect):S.selected.delete(x.dataset.cardselect);drawProducts(d)});
document.getElementById('pager').innerHTML=`<button class="secondary" ${S.page<=1?'disabled':''} id="prev">Anterior</button><span class="muted">Página ${d.page} de ${Math.max(1,d.pages)} · ${d.total} productos</span><button class="secondary" ${S.page>=d.pages?'disabled':''} id="next">Siguiente</button>`;document.getElementById('prev').onclick=()=>{S.page--;load()};document.getElementById('next').onclick=()=>{S.page++;load()};let bc=document.getElementById('bulkcat');if(bc)bc.onchange=()=>bc.value&&bulk('category',bc.value);[['pub','publish'],['unpub','unpublish'],['delbulk','delete']].forEach(([id,a])=>{let b=document.getElementById(id);if(b)b.onclick=()=>bulk(a)});let clear=document.getElementById('clear');if(clear)clear.onclick=()=>{S.selected.clear();drawProducts(d)}}
async function quickSave(id){let name=document.querySelector(`[data-qname="${id}"]`).value,price=document.querySelector(`[data-qprice="${id}"]`).value,fd=new FormData();fd.set('name',name);fd.set('price',price);try{await api(`/api/admin/products/${id}`,{method:'PATCH',body:fd});toast('Nombre y precio guardados');load()}catch(e){toast(e.message)}}
function card(r){return `<article class="card"><input type="checkbox" data-cardselect="${r.id}" ${S.selected.has(r.id)?'checked':''} style="position:absolute;margin:9px"><img src="${r.imageUrl||''}" alt="${esc(r.name)}"><div class="cardbody"><div class="cardtitle">${esc(r.name)||'Sin nombre'}</div><div class="price">${money(r.price)}</div><span class="badge">${stateNames[r.status]}</span><div class="cardfoot"><span class="muted">${esc(r.category.name)}</span><button class="secondary" data-edit="${r.id}">Editar</button></div></div></article>`}
async function bulk(action,value){if(action==='delete'&&!confirm(`¿Eliminar ${S.selected.size} productos?`))return;try{await api('/api/admin/products/bulk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids:[...S.selected],action,value})});S.selected.clear();toast('Cambios guardados');render()}catch(e){toast(e.message)}}
async function showHistory(id){try{let d=await api(`/api/admin/products/${id}/history`);let rows=d.items.map(x=>`<div class="notice"><b>${esc(x.action)}</b> · ${esc(x.at)}<div class="muted">${esc(x.snapshot?.name||'')} ${x.snapshot?.price?money(x.snapshot.price):''}</div></div>`).join('')||'<p>Sin cambios registrados.</p>';document.getElementById('overlay').innerHTML=`<div class="modal"><section class="dialog"><h2>Historial del producto</h2>${rows}<button id="historyClose">Cerrar</button></section></div>`;document.getElementById('historyClose').onclick=()=>document.getElementById('overlay').innerHTML=''}catch(e){toast(e.message)}}
function editor(r=null){let id=r?.id, tmp='';document.getElementById('overlay').innerHTML=`<div class="modal"><form class="dialog" id="editform"><h2>${id?'Editar producto':'Nuevo producto'}</h2><img class="preview" id="preview" src="${r?.imageUrl||''}"><label class="formrow">Fotografía <input class="field" type="file" name="image" accept="image/jpeg,image/png,image/webp"></label><div class="formrow"><label>Nombre</label><input class="field" name="name" value="${esc(r?.name)}" autofocus></div><div class="formrow"><label>Precio (ARS)</label><input class="field" name="price" type="number" min="0.01" step="0.01" value="${r?.price??''}"></div><div class="formrow"><label>Categoría</label><select class="field" name="category_id">${cats.map(c=>`<option value="${c[0]}" ${(r?.category?.slug||S.category||'bazar')===c[0]?'selected':''}>${esc(c[1])}</option>`).join('')}</select></div><div class="formrow"><label>Estado</label><select class="field" name="status">${Object.entries(stateNames).map(([k,v])=>`<option value="${k}" ${r?.status===k?'selected':''}>${v}</option>`).join('')}</select></div><div class="actions"><button>Guardar</button><button type="button" class="secondary" id="saveNext">Guardar y cargar otro</button><button type="button" class="secondary" id="duplicate">Duplicar</button>${id?`<button type="button" class="secondary" id="history">Historial</button>`:``}<button type="button" class="secondary" id="close">Cerrar</button>${id?'<button type="button" class="danger" id="remove">Eliminar</button>':''}</div><p class="muted">Los productos sin completar quedan como borrador.</p></form></div>`;
let form=document.getElementById('editform'), f=form.elements.image;let hb=document.getElementById('history');if(hb)hb.onclick=()=>showHistory(id);f.onchange=()=>{if(f.files[0])document.getElementById('preview').src=URL.createObjectURL(f.files[0])};document.getElementById('close').onclick=()=>document.getElementById('overlay').innerHTML='';document.getElementById('duplicate').onclick=async()=>{if(!id)return toast('Guardá primero el producto');try{await api(`/api/admin/products/${id}/duplicate`,{method:'POST'});toast('Producto duplicado como borrador');render()}catch(e){toast(e.message)}};let rem=document.getElementById('remove');if(rem)rem.onclick=async()=>{if(confirm('¿Eliminar este producto?')){await api(`/api/admin/products/${id}`,{method:'DELETE'});document.getElementById('overlay').innerHTML='';toast('Producto eliminado');render()}};
async function save(next){let fd=new FormData(form);try{let file=fd.get('image');fd.delete('image');if(file&&file.size){let t=await uploadTicket(file);await transfer(file,t,p=>toast('Subiendo fotografía '+Math.round(p*100)+'%'));fd.set('image_key',t.key)}await api(id?`/api/admin/products/${id}`:'/api/admin/products',{method:id?'PATCH':'POST',body:fd});toast('Producto guardado');if(next){form.reset();document.getElementById('preview').src='';id=null;form.elements.status.value='draft'}else{document.getElementById('overlay').innerHTML='';render()}}catch(e){toast(e.message)}}form.onsubmit=e=>{e.preventDefault();save(false)};document.getElementById('saveNext').onclick=()=>save(true)}
function bulkUpload(){document.getElementById('overlay').innerHTML=`<div class="modal"><section class="dialog"><h2>Carga masiva de fotografías</h2><div class="drop" id="drop">Arrastrá las imágenes aquí o <label style="color:#18583e;text-decoration:underline;cursor:pointer">seleccionalas<input id="files" type="file" accept="image/jpeg,image/png,image/webp" multiple hidden></label><div class="muted">JPG, PNG o WEBP · hasta 20 MB cada una</div></div><div id="progress" class="notice hidden"></div><div class="actions"><select class="field" id="bulkCategory">${cats.map(c=>`<option value="${c[0]}">${esc(c[1])}</option>`).join('')}</select><button class="secondary" id="applyCategory">Asignar a todas</button></div><div id="review" class="review"></div><div class="actions"><button id="saveall" disabled>Guardar todos como pendientes</button><button class="secondary" id="cancelbulk">Cerrar</button></div></section></div>`;let files=[],items=[],duplicateHashes=new Set();let review=document.getElementById('review'), progress=document.getElementById('progress');function add(fs){for(let f of fs){if(!/^image\/(jpeg|png|webp)$/.test(f.type)){toast(`${f.name}: formato no permitido`);continue}if(f.size>20*1024*1024){toast(`${f.name}: supera 20 MB`);continue}if(files.some(x=>x.name===f.name&&x.size===f.size)){toast(`${f.name}: repetida en la selección`);continue}files.push(f)}draw();detectDuplicates()}async function detectDuplicates(){try{let hashes=[];for(let f of files){let bytes=await f.arrayBuffer(),digest=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",bytes))).map(x=>x.toString(16).padStart(2,"0")).join("");hashes.push(digest);f.digest=digest}let repeated=new Set(hashes.filter((x,i)=>hashes.indexOf(x)!==i)),server=await api("/api/admin/images/check",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({digests:[...new Set(hashes)]})});duplicateHashes=new Set([...repeated,...server.duplicates]);document.querySelectorAll(".reviewitem").forEach((el,i)=>{if(duplicateHashes.has(files[i].digest)){let badge=document.createElement("div");badge.className="notice";badge.textContent="Imagen duplicada; revisar";el.insertBefore(badge,el.children[1])}});progress.textContent=`${files.length} fotografías preparadas · ${duplicateHashes.size} duplicados para revisar`}catch(e){}}function draw(){items=files.map((f,i)=>({file:f,name:f.name.replace(/\.[^.]+$/,'').replace(/[_-]+/g,' '),url:URL.createObjectURL(f),duplicate:duplicateHashes.has(f.digest)}));review.innerHTML=items.map((x,i)=>`<div class="reviewitem"><img src="${x.url}">${x.duplicate?'<div class="notice">Imagen duplicada; revisar</div>':''}<button class="secondary" data-remove="${i}">Quitar</button><input class="field" data-name="${i}" placeholder="Nombre del producto" value="${esc(x.name)}"><input class="field" data-price="${i}" placeholder="Precio (opcional)" type="number" min="0.01" step="0.01"><select class="field" data-cat="${i}">${cats.map(c=>`<option value="${c[0]}" ${c[0]===(S.category||'bazar')?'selected':''}>${esc(c[1])}</option>`).join('')}</select></div>`).join('');progress.textContent=`${files.length} fotografías preparadas · ${duplicateHashes.size} duplicados para revisar`;progress.classList.toggle('hidden',!files.length);document.getElementById('saveall').disabled=!files.length;document.querySelectorAll('[data-remove]').forEach(b=>b.onclick=()=>{files.splice(+b.dataset.remove,1);draw()})}
document.getElementById('applyCategory').onclick=()=>document.querySelectorAll('[data-cat]').forEach(x=>x.value=document.getElementById('bulkCategory').value);document.getElementById('files').onchange=e=>add(e.target.files);let drop=document.getElementById('drop');drop.ondragover=e=>{e.preventDefault();drop.classList.add('over')};drop.ondragleave=()=>drop.classList.remove('over');drop.ondrop=e=>{e.preventDefault();drop.classList.remove('over');add(e.dataTransfer.files)};document.getElementById('cancelbulk').onclick=()=>document.getElementById('overlay').innerHTML='';document.getElementById('saveall').onclick=async()=>{let btn=document.getElementById('saveall');btn.disabled=true;let ok=0;for(let i=0;i<files.length;i++){let card=review.children[i],fd=new FormData();fd.set('name',card.querySelector('[data-name]').value);fd.set('price',card.querySelector('[data-price]').value);fd.set('category_id',card.querySelector('[data-cat]').value);fd.set('status','pending');try{let t=await uploadTicket(files[i]);await transfer(files[i],t,p=>{progress.textContent=`Fotografía ${i+1}/${files.length}: ${Math.round(p*100)}% · ${ok} fichas guardadas`});fd.set('image_key',t.key);await api('/api/admin/products',{method:'POST',body:fd});ok++}catch(e){toast(`${files[i].name}: ${e.message}`)}progress.textContent=`${i+1} de ${files.length} procesadas · ${ok} guardadas`}toast(`${ok} productos guardados`);if(ok===files.length){document.getElementById('overlay').innerHTML='';render()}else btn.disabled=false}}
api('/api/admin/session').then(render).catch(showLogin);
</script></body></html>'''
