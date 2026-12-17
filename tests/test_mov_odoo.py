import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from routers.mov_odoo import analizar, por_documento, orden_ubic
fallas=[]
def ok(c,m):
    if not c: fallas.append(m)
def mv(i,f,q,o,d,oi,di,t,pk="P1"): return dict(id=i,fecha=f,cantidad=q,origen=o,destino=d,orig_int=oi,dest_int=di,tipo=t,picking=pk,ov="OV1",cliente="C")
ok(orden_ubic("A-2")<orden_ubic("A-10"),"orden natural")
movs=[mv(1,"2026-01-01",5,"PROV","A-1",False,True,"entrada"),
      mv(2,"2026-01-02",5,"PROV","A-2",False,True,"entrada"),
      mv(3,"2026-03-01",5,"A-1","CLI",True,False,"OV","P1"),   # vacia A-1: correcto
      mv(4,"2026-03-01",2,"A-2","CLI",True,False,"OV","P1"),   # siguiente: correcto
      mv(5,"2026-03-02",1,"A-2","CLI",True,False,"OV","P2"),
      mv(6,"2026-03-03",1,"A-2","CLI",True,False,"OV","P3")]
r=analizar(movs)["movimientos"]
ok(all(x["aviso"]=="" for x in r),"secuencia correcta sin avisos: "+str([x["aviso"] for x in r]))
movs2=[movs[0],movs[1],mv(3,"2026-03-01",2,"A-2","CLI",True,False,"OV","P9")]  # toma de A-2 habiendo A-1
r2=analizar(movs2)["movimientos"]
ok(r2[2]["aviso"]=="habia_antes" and r2[2]["antes_en"]=="A-1" and r2[2]["antes_cant"]==5,"debia avisar")
ok(por_documento(r2[2:])[0]["avisos"]==1,"resumen por documento")
ok(analizar(movs[:2]+[mv(3,"x",9,"A-1","CLI",True,False,"OV")])["movimientos"][2]["aviso"]=="sin_existencia","sin existencia")
print("FALLAS:", fallas or "ninguna")
