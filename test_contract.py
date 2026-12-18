"""Integration tests against a dedicated Supabase test project. Never point these at production."""
import io, os, uuid
import pytest
from fastapi.testclient import TestClient

required=("DATABASE_URL","SUPABASE_URL","SUPABASE_SERVICE_ROLE_KEY","ADMIN_PASSWORD","SESSION_SECRET")
if any(not os.getenv(x) for x in required):
    pytest.skip("Set dedicated Supabase integration-test environment variables",allow_module_level=True)

import app as catalog
client=TestClient(catalog.app,base_url="https://testserver")

@pytest.fixture(scope="module",autouse=True)
def login():
    response=client.post("/api/admin/login",json={"password":os.environ["ADMIN_PASSWORD"]})
    assert response.status_code==200

def make_image(color):
    from PIL import Image
    out=io.BytesIO(); Image.new("RGB",(32,32),color).save(out,"PNG"); return out.getvalue()

def upload_image(raw):
    ticket=client.post("/api/admin/images/upload-ticket",json={"name":"test.png","type":"image/png","size":len(raw)}).json()
    assert ticket.get("tusEndpoint","").endswith("/storage/v1/upload/resumable")
    assert "SUPABASE_SERVICE_ROLE_KEY" not in ticket
    import requests
    r=requests.put(ticket["uploadUrl"],params={"token":ticket["token"]} if ticket.get("token") and "token=" not in ticket["uploadUrl"] else None,headers={"Content-Type":"image/png"},data=raw)
    assert r.status_code in (200,201)
    return ticket["key"]

def test_signed_tus_upload_resumes_from_offset():
    import base64, requests
    size=7*1024*1024
    ticket=client.post("/api/admin/images/upload-ticket",json={"name":"large-test.png","type":"image/png","size":size}).json()
    metadata={"bucketName":ticket["bucket"],"objectName":ticket["key"],"contentType":"image/png","cacheControl":"3600"}
    encoded=",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k,v in metadata.items())
    created=requests.post(ticket["tusEndpoint"],headers={"Tus-Resumable":"1.0.0","Upload-Length":str(size),"Upload-Metadata":encoded,"x-signature":ticket["token"]},timeout=30)
    assert created.status_code in (201,204),created.text
    location=created.headers["Location"]
    if location.startswith("/"):
        from urllib.parse import urljoin
        location=urljoin(ticket["tusEndpoint"],location)
    first=os.urandom(5*1024*1024)
    uploaded=requests.patch(location,headers={"Tus-Resumable":"1.0.0","Upload-Offset":"0","Content-Type":"application/offset+octet-stream"},data=first,timeout=60)
    assert uploaded.status_code==204 and uploaded.headers.get("Upload-Offset")==str(len(first))
    check=requests.head(location,headers={"Tus-Resumable":"1.0.0"},timeout=30)
    assert check.status_code==200 and check.headers.get("Upload-Offset")==str(len(first))
    remaining=os.urandom(size-len(first))
    final=requests.patch(location,headers={"Tus-Resumable":"1.0.0","Upload-Offset":str(len(first)),"Content-Type":"application/offset+octet-stream"},data=remaining,timeout=60)
    assert final.status_code==204 and final.headers.get("Upload-Offset")==str(size)
    catalog.storage_delete(ticket["key"])

def test_auth_public_filter_and_private_admin():
    client.post("/api/admin/logout")
    assert client.get("/api/admin/summary").status_code==401
    assert client.post("/api/admin/login",json={"password":"wrong-test-password"}).status_code==401
    assert client.post("/api/admin/login",json={"password":os.environ["ADMIN_PASSWORD"]}).status_code==200
    assert client.get("/api/public/products").status_code==200

def test_catalog_image_edit_publish_delete_and_export():
    ident="Integration "+str(uuid.uuid4())
    image_key=upload_image(make_image("red"))
    categories=client.get("/api/admin/categories").json()["items"]
    product=client.post("/api/admin/products",data={"name":ident,"price":"1234.50","category_id":categories[0]["slug"],"status":"pending","image_key":image_key})
    assert product.status_code==200,product.text
    pid=product.json()["id"]
    assert all(x["name"]!=ident for x in client.get("/api/public/products").json()["items"])
    assert client.patch(f"/api/admin/products/{pid}",data={"status":"published","name":ident+" edit","price":"1500","category_id":categories[1]["slug"]}).status_code==200
    found=client.get(f"/api/public/products/{pid}")
    assert found.status_code==200 and found.json()["price"]==1500
    assert client.get(found.json()["imageUrl"]).status_code==200
    image_response=client.get(found.json()["imageUrl"])
    assert "immutable" in image_response.headers.get("cache-control","")
    assert "max-age=31536000" in image_response.headers.get("cache-control","")
    admin_image=client.get("/api/admin/products",params={"q":ident}).json()["items"][0]["imageUrl"]
    assert "no-store" in client.get(admin_image).headers.get("cache-control","")
    replacement=upload_image(make_image("blue"))
    assert client.patch(f"/api/admin/products/{pid}",data={"image_key":replacement}).status_code==200
    assert client.get(f"/api/public/products/{pid}").json()["imageUrl"]!=found.json()["imageUrl"]
    assert "immutable" in client.get(client.get(f"/api/public/products/{pid}").json()["imageUrl"]).headers.get("cache-control","")
    assert client.get("/api/admin/products",params={"q":ident,"category":categories[1]["slug"],"sort":"price_desc"}).json()["total"]==1
    assert client.get("/api/admin/products/"+pid+"/history").json()["items"]
    assert any(x["id"]==pid for x in client.get("/api/admin/export").json()["items"])
    duplicate=client.post(f"/api/admin/products/{pid}/duplicate")
    assert duplicate.status_code==200 and duplicate.json()["status"]=="draft"
    duplicate_id=duplicate.json()["id"]
    assert client.delete(f"/api/admin/products/{duplicate_id}").status_code==200
    assert client.get(f"/api/public/products/{duplicate_id}").status_code==404

def test_backup_contains_catalog_and_assets():
    response=client.get("/api/admin/backup")
    assert response.status_code==200 and response.headers["content-type"]=="application/zip"
    import zipfile
    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        assert "catalog.json" in z.namelist()
        payload=__import__("json").loads(z.read("catalog.json"))
        assert payload["format"]=="catalog-backup-v2"
        assert payload["images"] and any(x.startswith("objects/") for x in z.namelist())

def test_json_import_and_bulk_category_publish_validation():
    import json
    categories=client.get("/api/admin/categories").json()["items"]
    ident=str(uuid.uuid4())
    data={"items":[{"id":ident,"name":"Import test","price":1200,"category":{"slug":categories[0]["slug"]}}]}
    response=client.post("/api/admin/import",files={"file":("catalog.json",json.dumps(data).encode(),"application/json")})
    assert response.status_code==200 and response.json()["imported"]==1
    assert client.post("/api/admin/products/bulk",json={"ids":[ident],"action":"category","value":categories[1]["slug"]}).status_code==200
    assert client.post("/api/admin/products/bulk",json={"ids":[ident],"action":"publish"}).status_code==422
    assert client.delete(f"/api/admin/products/{ident}").status_code==200

@pytest.mark.skipif(os.getenv("RUN_DESTRUCTIVE_RESTORE_TESTS")!="1",reason="requires a disposable database; full-catalog restore")
def test_restore_round_trip():
    backup=client.get("/api/admin/backup").content
    ticket=client.post("/api/admin/images/upload-ticket",json={"name":"backup.zip","type":"application/zip","size":len(backup),"purpose":"backup"}).json()
    import requests
    response=requests.put(ticket["uploadUrl"],params={"token":ticket["token"]} if ticket.get("token") and "token=" not in ticket["uploadUrl"] else None,headers={"Content-Type":"application/zip"},data=backup)
    assert response.status_code in (200,201)
    restored=client.post("/api/admin/restore",json={"key":ticket["key"],"confirm":"RESTAURAR CATÁLOGO"})
    assert restored.status_code==200,restored.text
