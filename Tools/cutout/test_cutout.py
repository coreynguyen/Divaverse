"""GUI and pipeline tests with a dummy matte (no model or GPU needed): python -m pytest Tools/cutout
Linux needs a display: xvfb-run -a python -m pytest Tools/cutout"""
import os,time,shutil,threading,numpy as np,pytest,sys
from pathlib import Path
from PIL import Image,ImageDraw
import AI_Cutout_Tool_Divaverse as M
class F(M.EngineBase):
    name="transparent_bg";label="fake";boom=False;slow=0;seen=[]
    def load(s,d,log=print,**k):
        if F.boom: raise SystemExit("boom")
    def matte(s,rgb): time.sleep(F.slow); return ((rgb.min(2)<200)*255).astype(np.uint8)
    def device_info(s): return "fake"
def img(p,c="purple",ext=None):
    p.parent.mkdir(exist_ok=True,parents=True); im=Image.new("RGB",(208,312),"white");ImageDraw.Draw(im).ellipse((60,20,150,290),fill=c);im.save(p);return str(p)
def spin(a,t=8,until=None):
    e=time.time()+t
    while time.time()<e:
        a.root.update(); time.sleep(.01)
        if until and until(): 
            for _ in range(20): a.root.update(); time.sleep(.01)
            return
    if until: raise TimeoutError
@pytest.fixture
def app(tmp_path,monkeypatch):
    monkeypatch.setattr(F,"matte",F.matte)
    monkeypatch.setattr(M,"STATE_DIR",tmp_path/"st"); monkeypatch.setattr(M,"legacy_settings_path",lambda:tmp_path/"no")
    monkeypatch.setitem(M.ENGINES,"transparent_bg",F); F.boom=False;F.slow=0
    o=M.Options(engine="transparent_bg",output=str(tmp_path/"out"))
    a=M.App([],o); spin(a,60,lambda:a.ready); yield a
    a.root.destroy()
idle=lambda a:(lambda:a.worker is None)
st=lambda a:[a.entries[i].state for i in a.order]
def test_fail_retry(app,tmp_path):
    F.boom=True; app.add_paths([img(tmp_path/"a.png")]); app.run_clicked(); spin(app,8,idle(app))
    assert st(app)==["failed"] and app.banner.winfo_ismapped()
    F.boom=False; app.run_clicked(); spin(app,8,idle(app)); assert st(app)==["done"] and not app.banner.winfo_ismapped()
    spin(app,1); assert app.preview.images[1] is not None
    w=[c.winfo_width() for c in app.preview.canvases]; assert abs(w[0]-w[1])<=8
    app.V["post"].set("None"); assert "Redo" in app.run_btn.cget("text"); app.run_clicked(); spin(app,8,idle(app))
    assert app.entries[app.order[0]].made_with.endswith("None") and len(os.listdir(tmp_path/"out"))==1
def test_collisions(app,tmp_path):
    app.add_paths([img(tmp_path/"a/g.png"),img(tmp_path/"b/g.png","green"),img(tmp_path/"a/g.jpg","red")])
    for _ in 1,2: app.start(list(app.order)); spin(app,8,idle(app)); assert sorted(os.listdir(tmp_path/"out"))==["g.png","g_2.png","g_3.png"]
def test_source_safe(app,tmp_path):
    p=img(tmp_path/"a/g.png"); b=Path(p).read_bytes(); app.V["output"].set(str(tmp_path/"a")); app.add_paths([p]); app.run_clicked(); spin(app,8,idle(app))
    assert Path(p).read_bytes()==b and (tmp_path/"a/g_cutout.png").exists()
def test_stop(app,tmp_path):
    F.slow=.4; app.V["start_on_add"].set(True); app.add_paths([img(tmp_path/f"{i}.png") for i in range(4)]); spin(app,.2); app.run_clicked(); spin(app,2.5)
    assert app.worker is None and st(app).count("queued")>=2
def test_sequence(app,tmp_path):
    app.V["naming"].set("sequence"); app.V["start_on_add"].set(True)
    app.add_paths([img(tmp_path/"a.png")]); spin(app,8,idle(app)); app.add_paths([img(tmp_path/"b.png")]); spin(app,8,idle(app))
    assert sorted(os.listdir(tmp_path/"out"))==["0001.png","0002.png"]
    app.start(list(app.order)); spin(app,8,idle(app)); assert len(os.listdir(tmp_path/"out"))==2
def test_folder_partial(app,tmp_path):
    for i in range(12): img(tmp_path/f"f/{i}.png")
    F.slow=.1; app.add_paths([str(tmp_path/"f")]); app.run_clicked(); spin(app,.5); app.stop(); spin(app,8,idle(app)); assert st(app)==["stopped"]
def test_waits_for_button(app,tmp_path):
    (tmp_path/"no").write_text('{"auto_process": true}'); assert not M.load_settings().start_on_add  # old saved setting
    app.add_paths([img(tmp_path/"a.png")]); spin(app,1)
    assert st(app)==["queued"] and app.worker is None and not (tmp_path/"out").exists()
    app.run_clicked(); spin(app,8,idle(app)); assert st(app)==["done"]
    app.add_paths([img(tmp_path/"b.png")]); spin(app,1); assert st(app)==["done","queued"]
def test_drop_while_busy_waits(app,tmp_path):
    F.slow=.5; app.add_paths([img(tmp_path/"a.png")]); app.run_clicked(); app.add_paths([img(tmp_path/"b.png")]); spin(app,2)
    assert st(app)==["done","queued"]
def test_banner_repair_during_run(app,tmp_path,monkeypatch):
    ran=[]; monkeypatch.setattr(M,"spawn_self",lambda *a:ran.append(a[1:])); monkeypatch.setattr(app,"on_close",lambda:None)
    F.slow=.5; app.add_paths([img(tmp_path/"a.png")]); app.run_clicked(); app._post("problem","CPU only","rembg_gpu"); spin(app,.2)
    assert app.banner_btn.cget("text")=="Install GPU support"
    app.banner_btn.invoke(); assert not ran; spin(app,8,lambda:bool(ran)); assert ran==[("--repair","rembg_gpu")]
def test_unreadable_sources_say_why(app,tmp_path):
    a,b=tmp_path/"a.png",tmp_path/"b.png"; img(a); b.write_bytes(b"\0\0\0\x1cftypavif"+b"\0"*99)
    app.add_paths([str(tmp_path/"never.png"),str(a),str(b)]); assert len(app.order)==2 and app.banner_text.cget("text")
    spin(app,8,lambda:app.preview.images[0] is not None)  # Windows cannot delete it while the preview reads it
    os.remove(a); app.run_clicked(); spin(app,8,idle(app)); spin(app,.5)
    assert "no longer at" in app.banner_text.cget("text") and app.banner.winfo_ismapped()
    assert "no longer at" in app.preview.texts[0] and "no longer at" in app.preview.texts[1]
    assert "AVIF" in app.entries[app.order[1]].error
def test_rembg_matte_is_not_thresholded(monkeypatch):
    import types
    seen={}; monkeypatch.setitem(sys.modules,"rembg",types.SimpleNamespace(remove=lambda im,**k:(seen.update(k),im.convert("L"))[1]))
    M.RembgEngine().matte(np.zeros((4,4,3),np.uint8)); assert not seen.get("post_process_mask")
def sheer_scene():
    """White studio, skin body, 30% purple veil hanging off it, a white badge with a dark rim on the veil."""
    F=np.float32([110,40,160]); I=np.full((300,300,3),255,np.float32); m=np.zeros((300,300),np.uint8); al=np.zeros((300,300),np.float32)
    al[50:250,40:200]=.3; I[50:250,40:200]=.3*F+.7*255; m[50:250,40:200]=250
    I[40:260,160:240]=(230,197,181); m[40:260,160:240]=255; al[40:260,160:240]=1
    yy,xx=np.mgrid[0:300,0:300]; r=np.hypot(yy-150,xx-100); I[r<30]=(70,25,100); I[r<22]=255; m[r<30]=255; al[r<30]=1
    return I.astype(np.uint8),m,al
def test_sheer_recovers_alpha():
    I,m,al=sheer_scene(); density=1-40/255  # true light loss of this fabric at full density
    fg,a,w,why=M.sheer_cutout(I,m,"",round((1-density)*100)); assert not why
    a=a/255; assert abs(a[80,60]-.3)<.03 and np.abs(fg[80,60].astype(int)-(110,40,160)).max()<12  # veil: true alpha and colour
    assert a[150,200]>.98 and a[150,100]>.98 and a[10,10]==0  # skin and white badge stay solid
    back=fg*a[...,None]+255*(1-a[...,None]); assert np.abs(back-I)[m>0].mean()<1.5
    assert "plain" in M.sheer_cutout(np.random.default_rng(0).integers(0,255,I.shape,np.uint8),m)[3]
def test_sheer_gui_pick_and_keep(app,tmp_path):
    I,_,_=sheer_scene(); p=tmp_path/"v.png"; Image.fromarray(I).save(p); app.add_paths([str(p)]); spin(app,8,lambda:app.preview.images[0] is not None)
    app.V["sheer"].set(True); spin(app,.3); assert app.sheer_box.winfo_ismapped()
    c=app.preview.canvases[0]; s=app.preview._scale(c,app.preview.images[0]); at=lambda x,y:dict(x=int(c.winfo_width()/2+(x-150)*s),y=int(c.winfo_height()/2+(y-150)*s))
    app.pick_fabric(); c.event_generate("<ButtonPress-1>",**at(60,80)); app.root.update(); assert app.opts.sheer_color=="#%02x%02x%02x"%tuple(I[80,60])
    app.pick_solid(); c.event_generate("<ButtonPress-1>",**at(60,80)); app.root.update(); e=app.entries[app.order[0]]; assert abs(e.keep[0][0]-.2)<.02
    app.reset_solid(); app.V["post"].set("None"); app.run_clicked(); spin(app,8,idle(app)); out=np.asarray(Image.open(e.output)); assert e.made_with.startswith("See-through")
def test_sheer_leaves_solid_parts_in_fabric_colour():
    I,m,_=sheer_scene(); I[5:45,60:140]=(125,85,150); m[5:45,60:140]=255  # solid horn in the veil's own hue
    a=M.sheer_cutout(I,m)[1]; assert a[10:40,70:130].min()>250 and a[80,60]<120
def test_sheer_leaves_shiny_black_solid():
    I,m,_=sheer_scene(); I[262:296,20:120]=12; m[262:296,20:120]=255  # black boot with white and lilac reflections
    I[262:270,40:90]=250; I[275:283,30:100]=(205,185,222)
    a=M.sheer_cutout(I,m)[1]; assert a[264:294,24:116].min()>250 and a[80,60]<120
def test_sheer_offer(app,tmp_path):
    I,m,_=sheer_scene(); I[100:130,170:200]=(240,150,175); p=tmp_path/"v.png"; Image.fromarray(I).save(p)
    assert M.has_sheer(I,m) and M.sheer_cutout(I,m)[1][115,185]>250  # pink patch stays solid beside purple fabric
    app.V["post"].set("None"); app.add_paths([str(p),img(tmp_path/"plain.png","navy")]); M.ENGINES["transparent_bg"].matte=lambda s,r:m if r.shape[0]==300 else ((r.min(2)<200)*255).astype(np.uint8)
    app.run_clicked(); spin(app,8,idle(app)); spin(app,.3); assert app.banner_btn.cget("text")=="Turn on and redo"
    app.banner_btn.invoke(); spin(app,8,idle(app)); spin(app,.3); a,b=(app.entries[i] for i in app.order)
    assert app.opts.sheer and a.made_with.startswith("See") and not b.made_with.startswith("See") and not app.banner.winfo_ismapped()
    assert np.asarray(Image.open(a.output))[80,60,3]<140
def test_pick():
    store=r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.10_x\python.exe"; reg=r"C:\Users\me\AppData\Local\Programs\Python\Python310\python.exe"
    ok=lambda p:{"core":True}
    assert M.pick_python(store,"",[store,reg],ok)==reg and M.pick_python(store,"",[store,reg],lambda p:{})==store
    assert M.pick_python(reg,"",[store,reg],ok)==reg and M.pick_python(reg,store,[],ok)==store
def test_pip():
    assert M.pip_steps("rembg_gpu",{"onnxruntime-gpu":"1.18.0","rembg":"2"},True,(3,10))==[["install","--upgrade","onnxruntime-gpu>=1.21,<1.24"]]
    s=M.pip_steps("rembg_gpu",{"onnxruntime":"1","onnxruntime-gpu":"1"},False,(3,10)); assert s[0][:2]==["uninstall","-y"] and "[cuda,cudnn]" in s[1][2] and "rembg" in s[1]
FAKE_WORKER='''import sys,json,numpy as np
print("loading noise",file=sys.stderr); print(json.dumps({"ok":True,"gpu":"fake"}),flush=True)
for line in sys.stdin:
    r=json.loads(line); a=np.load(r["input"]).astype(np.uint16)*257
    if a.shape[0]==99: sys.exit(7)
    if a.shape[0]==98: print(json.dumps({"ok":False,"error":"boom"}),flush=True); continue
    alpha=np.where(a[...,1]>1.3*np.maximum(a[...,0],a[...,2]),0,65535).astype(np.uint16)
    np.save(r["output"],np.dstack([a,alpha])); print(json.dumps({"ok":True}),flush=True)
'''
@pytest.fixture
def ck(tmp_path,monkeypatch):
    monkeypatch.setattr(M,"STATE_DIR",tmp_path/"st"); monkeypatch.setattr(M,"CK_WORKER",FAKE_WORKER); monkeypatch.setattr(M,"ck_python",lambda:Path(sys.executable))
    M.ck_dir().mkdir(parents=True); (M.ck_dir()/"installed.json").write_text('{"commit":"%s"}'%M.CK_COMMIT)
def green(h=120):
    I=np.full((h,100,3),(0,177,64),np.uint8); I[20:80,30:70]=(150,60,170); return I
def test_corridorkey_engine(ck):
    c=M.EngineCache(); o=M.Options(engine="corridorkey",post="Aggressive",sheer=True); e=c.get(o); notes=[]
    r=M.cut_out(e,green(),o,notes=notes); assert not notes and r[50,50].tolist()==[150,60,170,255] and r[5,5,3]==0
    assert c.get(o) is e
    with pytest.raises(RuntimeError,match="boom"): e.key(green(98))
    with pytest.raises(RuntimeError,match="exit code 7"): e.key(green(99))
    e2=c.get(o); assert e2 is not e and e2.alive()  # a dead helper is replaced
    white=np.full((120,100,3),255,np.uint8); white[20:80,30:70]=(0,177,64); M.cut_out(e2,white,o,notes=notes); assert "green or blue" in notes[0]
    p2=e2.proc; c.close(); assert p2.poll() is not None
def test_corridorkey_screen_and_despill():
    assert M.screen_colour(green())=="green" and M.screen_colour(np.full((50,50,3),255,np.uint8))=="" and M.screen_colour(np.full((50,50,3),(20,60,220),np.uint8))=="blue"
    assert M.despill(np.uint8([[[100,200,100]]]),"green",1).tolist()==[[[150,100,150]]] and M.despill(np.uint8([[[150,60,170]]]),"green",1).tolist()==[[[150,60,170]]]
def test_corridorkey_gui(app,ck,tmp_path):
    p=tmp_path/"g.png"; Image.fromarray(green()).save(p); app.V["engine"].set("corridorkey"); app._fill_engines(); app._sync()
    assert str(app.post_cb.cget("state"))=="disabled" and not app.sheer_box.winfo_ismapped()
    app.add_paths([str(p)]); app.run_clicked(); spin(app,15,idle(app)); spin(app,.3); e=app.entries[app.order[0]]
    assert e.state=="done" and e.made_with.startswith("CorridorKey") and np.asarray(Image.open(e.output))[50,50,3]==255; app.cache.close()
windows=pytest.mark.skipif(sys.platform!="win32",reason="Windows only")
@windows
def test_windows_environment():
    found=M.find_pythons(); print(found); assert found and M.probe_python(found[0]).get("core")
    assert M.load_cuda_dlls(["cudnn64_8.dll","kernel32.dll"])==["cudnn64_8.dll"]
@windows
def test_explorer_launch(tmp_path,monkeypatch):
    """The hand-over used by Setup and by a Store Python: explorer.exe -> .cmd -> this script."""
    d=tmp_path/"a b"; d.mkdir(); s=d/"probe.py"; s.write_text("import sys,pathlib;pathlib.Path(__file__).with_name('ok.txt').write_text(repr(sys.argv[1:]))")
    monkeypatch.setattr(M,"STATE_DIR",tmp_path/"st"); monkeypatch.setattr(M,"__file__",str(s))
    M.spawn_self(sys.executable,"--x","100% a&b.png")
    for _ in range(100):
        if (d/"ok.txt").exists(): break
        time.sleep(.2)
    time.sleep(.3); assert (d/"ok.txt").read_text()==repr(["--x","100% a&b.png"])
@windows
def test_native_drop(app):
    assert app.drop_mode.startswith(("native","tkinterdnd2"))
