"""Train the binary and ACNE04-LDL MobileNetV3 experiments locally."""

from __future__ import annotations

import hashlib
import io
import json
import math
import random
import statistics
import time
import zipfile
from collections import Counter
from pathlib import Path

import matplotlib
import numpy as np
import torch
from PIL import Image, ImageEnhance, ImageOps, ImageFilter
from sklearn.metrics import (accuracy_score, confusion_matrix, f1_score,
                             precision_recall_fscore_support, roc_auc_score)
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, Dataset
from torchvision import transforms

from models import AcneMobileNet
from ldl_model import LDLModel

matplotlib.use("Agg")
from matplotlib import pyplot as plt

ML = Path(__file__).resolve().parents[2]
BASE = ML / "runs/acne-mobilenet-comparison-20261030"
BINARY_MANIFEST = BASE / "binary-audit" / "manifest.json"
SEVERITY_MANIFEST = ML / "runs/acne04-wce-sam-seed-42/audit/manifest.json"
DEVICE = torch.device("cpu")
SEED = 42
BIN_MEAN, BIN_STD = [0.485, 0.456, 0.406], [0.229, 0.224, 0.225]
LDL_MEAN, LDL_STD = [0.45815152, 0.361242, 0.29348266], [0.2814769, 0.226306, 0.20132513]


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def hash_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def seed_all(seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.benchmark = True


def binary_cache(manifest):
    out = BASE / "binary"
    out.mkdir(parents=True, exist_ok=True)
    cache = out / "preprocessed256.npy"
    meta_path = out / "preprocessed256.json"
    if cache.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if (meta.get("source_fingerprint") == manifest["fingerprint"] and
                meta.get("sha256") == hash_file(cache)):
            return np.load(cache, mmap_mode="r", allow_pickle=False)
        raise RuntimeError("Existing binary cache provenance differs; refusing overwrite")
    tmp = cache.with_suffix(".tmp.npy")
    array = np.lib.format.open_memmap(tmp, mode="w+", dtype=np.uint8,
                                     shape=(len(manifest["records"]), 256, 256, 3))
    root = Path(manifest["root"])
    handles = {}
    try:
        for i, row in enumerate(manifest["records"]):
            row["cache_index"] = i
            rel = Path(row["archive"])
            archive = (root / rel).resolve(strict=True)
            if not archive.is_relative_to(root.resolve()):
                raise ValueError("Archive escaped audited root")
            if row["archive"] not in handles:
                handles[row["archive"]] = zipfile.ZipFile(archive)
            raw = handles[row["archive"]].read(row["member"])
            if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                raise ValueError(f"Image changed after audit: {row['id']}")
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
                im = ImageOps.exif_transpose(im).convert("RGB")
                im = im.resize((256, 256), Image.Resampling.BILINEAR)
                im = im.filter(ImageFilter.UnsharpMask(radius=1, percent=75, threshold=0))
                im = ImageEnhance.Contrast(im).enhance(1.4)
                array[i] = np.asarray(im, dtype=np.uint8)
            if (i + 1) % 250 == 0 or i + 1 == len(manifest["records"]):
                print(f"[binary cache] {i + 1}/{len(manifest['records'])}", flush=True)
    finally:
        for z in handles.values():
            z.close()
        array.flush()
    del array
    tmp.replace(cache)
    write_json(meta_path, {"source_fingerprint": manifest["fingerprint"],
                           "sha256": hash_file(cache), "shape": [len(manifest["records"]),256,256,3],
                           "processing": "EXIF RGB resize256 bilinear unsharp75 radius1 threshold0 contrast1.4"})
    return np.load(cache, mmap_mode="r", allow_pickle=False)


class BinaryImages(Dataset):
    def __init__(self, pixels, rows, train=False):
        self.cache_path = str(pixels.filename)
        self.pixels, self.rows, self.train = pixels, rows, train
        self.affine = transforms.RandomAffine(degrees=5, translate=(.02, .02))
        self.color = transforms.ColorJitter(brightness=.1, contrast=.1, saturation=.05)
        self.tensor = transforms.Compose([transforms.ToTensor(), transforms.Normalize(BIN_MEAN, BIN_STD)])

    def __len__(self):
        return len(self.rows)

    def __getstate__(self):
        return {**self.__dict__, "pixels": None}

    def __getitem__(self, idx):
        if self.pixels is None:
            self.pixels = np.load(self.cache_path, mmap_mode="r", allow_pickle=False)
        row = self.rows[idx]
        im = Image.fromarray(self.pixels[row["cache_index"]])
        if self.train:
            im = self.color(self.affine(im))
        return self.tensor(im), torch.tensor(float(row["label"])), idx


def binary_metrics(truth, scores):
    pred = (np.asarray(scores) >= .5).astype(int)
    precision, recall, _, _ = precision_recall_fscore_support(
        truth, pred, labels=[0, 1], zero_division=0)
    return {"accuracy": float(accuracy_score(truth, pred)),
            "macro_f1": float(f1_score(truth, pred, average="macro", zero_division=0)),
            "normal_precision": float(precision[0]), "normal_recall": float(recall[0]),
            "acne_precision": float(precision[1]), "acne_recall": float(recall[1]),
            "auroc": float(roc_auc_score(truth, scores)),
            "confusion_matrix": confusion_matrix(truth, pred, labels=[0, 1]).tolist()}


def eval_binary(model, loader):
    model.eval(); ys, ps, losses = [], [], []
    with torch.inference_mode():
        for x, y, _ in loader:
            x, y = x.to(DEVICE, non_blocking=True), y.to(DEVICE)
            logits = model(x).squeeze(1)
            losses.extend(F.binary_cross_entropy_with_logits(logits, y, reduction="none").cpu().tolist())
            ys.extend(y.cpu().int().tolist())
            ps.extend(logits.sigmoid().cpu().tolist())
    return np.asarray(ys), np.asarray(ps), float(np.mean(losses))


def sam_step(model, optimizer, x, y, weights, rho=.05):
    optimizer.zero_grad(set_to_none=True)
    logits = model(x).squeeze(1)
    loss = (F.binary_cross_entropy_with_logits(logits, y, reduction="none") * weights).mean()
    loss.backward()
    grads = [p.grad for p in model.parameters() if p.grad is not None]
    norm = torch.norm(torch.stack([g.norm(2) for g in grads]), 2)
    scale = rho / (norm + 1e-12)
    perturbs = []
    with torch.no_grad():
        for p in model.parameters():
            if p.grad is not None:
                e = p.grad * scale
                p.add_(e); perturbs.append((p, e))
    optimizer.zero_grad(set_to_none=True)
    second = F.binary_cross_entropy_with_logits(model(x).squeeze(1), y, reduction="none")
    (second * weights).mean().backward()
    with torch.no_grad():
        for p, e in perturbs:
            p.sub_(e)
    optimizer.step()
    return float(loss.detach()), float(second.mean().detach())


def train_binary():
    manifest = json.loads(BINARY_MANIFEST.read_text(encoding="utf-8"))
    claimed = manifest.pop("fingerprint")
    check = hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                      allow_nan=False).encode()).hexdigest()
    manifest["fingerprint"] = claimed
    if check != claimed:
        raise ValueError("Binary audit manifest fingerprint mismatch")
    for i, row in enumerate(manifest["records"]):
        row["cache_index"] = i
    pixels = binary_cache(manifest)
    rows = manifest["records"]
    train_rows = [r for r in rows if r["split"] == "train"]
    val_rows = [r for r in rows if r["split"] == "valid"]
    test_rows = [r for r in rows if r["split"] == "test"]
    counts = Counter(r["label"] for r in train_rows)
    out = BASE / "binary" / "seed-42"
    out.mkdir(parents=True, exist_ok=True)
    if (out / "history.json").exists():
        raise FileExistsError("Binary run exists; refusing to overwrite")
    seed_all(SEED)
    model = AcneMobileNet("binary", pretrained=True).to(DEVICE)
    head = model.network.classifier
    # AdamW + SAM, alpha=0.5 square-root class weighting; all originals are seen each epoch.
    class_w = {k: (len(train_rows) / (2 * counts[k])) ** .5 for k in (0, 1)}
    norm = (class_w[0] * counts[0] + class_w[1] * counts[1]) / len(train_rows)
    class_w = {k: v / norm for k, v in class_w.items()}
    extra_n = max(0, round((max(counts.values()) / min(counts.values())) ** .5 * min(counts.values())) - min(counts.values()))
    print(json.dumps({"task":"binary","device":(torch.cuda.get_device_name(DEVICE) if DEVICE.type == "cuda" else "cpu"),"train":len(train_rows),"valid":len(val_rows),"test":len(test_rows),"class_counts":counts,"class_weights":class_w,"sqrt_extra_per_epoch":extra_n},ensure_ascii=False),flush=True)
    train_ds = BinaryImages(pixels, train_rows, train=True)
    train_eval = DataLoader(BinaryImages(pixels, train_rows), batch_size=16, shuffle=False, num_workers=0)
    valid = DataLoader(BinaryImages(pixels, val_rows), batch_size=16, shuffle=False, num_workers=0)
    test = DataLoader(BinaryImages(pixels, test_rows), batch_size=16, shuffle=False, num_workers=0)
    optimizer = None
    best = (-1., -float("inf")); best_f1 = -1.; best_epoch = 0; patience = 0; history=[]
    scheduler = None
    for epoch in range(100):
        if epoch == 0:
            model.set_stage(True)
            optimizer = torch.optim.AdamW([{"params": model.network.classifier.parameters(), "lr": .001}], weight_decay=.0001)
        elif epoch == 1:
            model.set_stage(False)
            optimizer = torch.optim.AdamW([{"params": model.network.classifier.parameters(), "lr": .0001},
                                           {"params": model.network.features.parameters(), "lr": .00001}], weight_decay=.0001)
            scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(optimizer, mode="max", factor=.5, patience=2)
        indices = list(range(len(train_rows)))
        minority = min(counts, key=counts.get)
        candidates = [i for i, r in enumerate(train_rows) if r["label"] == minority]
        rng = random.Random(SEED + epoch)
        indices += [rng.choice(candidates) for _ in range(extra_n)]
        rng.shuffle(indices)
        loader = DataLoader(torch.utils.data.Subset(train_ds, indices), batch_size=16, shuffle=False, num_workers=4, pin_memory=True)
        model.train(); tic=time.perf_counter(); losses=[]
        for x, y, idx in loader:
            x, y = x.to(DEVICE, non_blocking=True), y.to(DEVICE)
            ws = torch.tensor([class_w[int(v)] for v in y.cpu().tolist()], device=DEVICE)
            loss, _ = sam_step(model, optimizer, x, y, ws)
            losses.append(loss)
        yv, pv, vl = eval_binary(model, valid)
        vm = binary_metrics(yv, pv)
        train_y, train_p, train_loss = eval_binary(model, train_eval)
        tm = binary_metrics(train_y, train_p)
        key = (vm["macro_f1"], -vl)
        improved = key > best
        f1_improved = vm["macro_f1"] > best_f1 + 1e-12
        if improved:
            best, best_epoch = key, epoch + 1
            torch.save({"model":model.cpu().state_dict(),"epoch":epoch+1,"validation":vm,
                        "train_config":{"batch_size":16,"max_epochs":100,"patience":10,"optimizer":"AdamW+SAM","rho":.05}},out/"best.pt")
            model.to(DEVICE)
        if f1_improved:
            best_f1 = vm["macro_f1"]
            patience = 0
        else:
            patience += 1
        if scheduler:
            scheduler.step(vm["macro_f1"])
        row={"epoch":epoch+1,"train_loss":float(np.mean(losses)),"train_eval_loss":train_loss,
             "train_macro_f1":tm["macro_f1"],"train_accuracy":tm["accuracy"],"valid_loss":vl,
             "valid_macro_f1":vm["macro_f1"],"valid_accuracy":vm["accuracy"],"valid_auroc":vm["auroc"],
             "selected":improved,"patience_used":patience,"seconds":time.perf_counter()-tic,
             "lr":[g["lr"] for g in optimizer.param_groups]}
        history.append(row); write_json(out/"history.json",history)
        print(json.dumps(row),flush=True)
        if epoch >= 1 and patience >= 10:
            print(f"[binary] early stopping at epoch {epoch+1}; best epoch {best_epoch}",flush=True);break
    ck=torch.load(out/"best.pt",weights_only=True,map_location="cpu")
    model.load_state_dict(ck["model"]); model.to(DEVICE).eval()
    yt,pt,tl=eval_binary(model,test); mt=binary_metrics(yt,pt)
    result={"best_epoch":best_epoch,"epochs_run":len(history),"test_loss":tl,"test":mt,
            "train_config":ck["train_config"],"manifest_fingerprint":manifest["fingerprint"],
            "preprocess_cache_sha256":hash_file(out.parent/"preprocessed256.npy")}
    torch.save({"schema":"acne-binary-mobilenet-v1","architecture":"MobileNetV3-Large ImageNet1K V2",
                "model_state":ck["model"],"threshold":.5,"class_mapping":{"normal":0,"acne":1},
                "preprocessing":{"size":256,"unsharp_percent":75,"contrast":1.4,"mean":BIN_MEAN,"std":BIN_STD},
                "metrics":result},out/"inference.pt")
    write_json(out/"summary.json",result)
    return history,result


def rotate_tensor(x, degrees):
    h,w=x.shape[-2:]
    rows,cols=torch.meshgrid(torch.arange(h,device=x.device,dtype=torch.float32),torch.arange(w,device=x.device,dtype=torch.float32),indexing="ij")
    r,c=rows-(h/2-.5),cols-(w/2-.5); a=math.radians(degrees)
    sr=(math.cos(a)*r-math.sin(a)*c+h/2-.5).clamp(0,h-2)
    sc=(math.sin(a)*r+math.cos(a)*c+w/2-.5).clamp(0,w-2)
    grid=torch.stack((sc*(2/(w-1))-1,sr*(2/(h-1))-1),dim=-1)[None].expand(x.shape[0],-1,-1,-1)
    return F.grid_sample(x,grid,mode="bilinear",padding_mode="border",align_corners=True)


class SeverityImages(Dataset):
    def __init__(self, pixels, records, fold, train=False):
        self.cache_path=str(pixels.filename);self.pixels,self.records,self.fold,self.train=pixels,records,fold,train
        self.crop=transforms.RandomCrop(224)
        self.flip=transforms.RandomHorizontalFlip(.5)
        self.to_tensor=transforms.ToTensor()
        self.normalize=transforms.Normalize(LDL_MEAN,LDL_STD)
    def __len__(self):return len(self.records)
    def __getstate__(self):return {**self.__dict__,"pixels":None}
    def __getitem__(self,i):
        if self.pixels is None:self.pixels=np.load(self.cache_path,mmap_mode="r",allow_pickle=False)
        row=self.records[i];im=Image.fromarray(self.pixels[row["cache_index"]])
        if self.train:
            im=self.flip(self.crop(im)); x=self.to_tensor(im)
            g=torch.Generator().manual_seed(SEED*1000003+self.fold*100003+row["cache_index"]+int(self.epoch)*97 if hasattr(self,"epoch") else SEED)
            angle=float(torch.empty(()).uniform_(-20,20,generator=g))
        else:
            x=self.to_tensor(im.resize((224,224),Image.Resampling.BILINEAR))
            angle=0.0
        x=self.normalize(x)
        names=(f"NNEW_trainval_{self.fold}.txt",f"NNEW_test_{self.fold}.txt")
        vals=[v for k,v in row["lesion_counts"].items() if k in names]
        if len(vals)!=1: raise ValueError(f"missing fold count {row['id']} fold{self.fold}")
        return x,torch.tensor([row["grade"],vals[0]],dtype=torch.long),i,angle


def rotate_batch(x, degrees):
    """Vectorized equivalent of the reference rotation, performed on the training GPU."""
    b,_,h,w=x.shape
    rows,cols=torch.meshgrid(torch.arange(h,device=x.device,dtype=torch.float32),
                             torch.arange(w,device=x.device,dtype=torch.float32),indexing="ij")
    r=(rows-(h/2-.5))[None];c=(cols-(w/2-.5))[None]
    a=torch.deg2rad(degrees.to(device=x.device,dtype=torch.float32))[:,None,None]
    sr=(torch.cos(a)*r-torch.sin(a)*c+h/2-.5).clamp(0,h-2)
    sc=(torch.sin(a)*r+torch.cos(a)*c+w/2-.5).clamp(0,w-2)
    grid=torch.stack((sc*(2/(w-1))-1,sr*(2/(h-1))-1),dim=-1)
    return F.grid_sample(x,grid,mode="bilinear",padding_mode="border",align_corners=True)


def ldl_loss(outputs, targets, sigma=3., lam=.6):
    grade,count,_=outputs
    count_target=targets[:,1].float()
    bins=torch.arange(1,66,device=count.device,dtype=torch.float32)
    q=torch.softmax(-.5*((bins[None,:]-count_target[:,None])/sigma)**2,dim=1)
    grade_q=torch.stack([q[:,:5].sum(1),q[:,5:20].sum(1),q[:,20:50].sum(1),q[:,50:].sum(1)],dim=1)
    count_grade=torch.stack([count[:,:5].sum(1),count[:,5:20].sum(1),count[:,20:50].sum(1),count[:,50:].sum(1)],dim=1)
    lg=F.kl_div(grade.log(),grade_q,reduction="batchmean")
    lc=F.kl_div(count.log(),q,reduction="batchmean")
    lcg=F.kl_div((count_grade+1e-4).log(),grade_q,reduction="batchmean")
    return (lg+lcg)*(lam/2)+lc*(1-lam)


def severity_eval(model, loader):
    model.eval();truth=[];pred=[];counts=[];count_truth=[]
    with torch.inference_mode():
        for x,t,_,_ in loader:
            x,t=x.to(DEVICE),t.to(DEVICE);g,c,group=model(x)
            scores=(g+group)/2;scores=scores/scores.sum(1,keepdim=True)
            truth.extend(t[:,0].cpu().tolist());pred.extend(scores.argmax(1).cpu().tolist())
            counts.extend(c.argmax(1).add(1).cpu().tolist());count_truth.extend(t[:,1].cpu().tolist())
    return {"accuracy":float(accuracy_score(truth,pred)),"macro_f1":float(f1_score(truth,pred,average="macro",zero_division=0)),
            "mae":float(np.mean(np.abs(np.asarray(truth)-np.asarray(pred)))),
            "count_mae":float(np.mean(np.abs(np.asarray(count_truth)-np.asarray(counts)))),
            "confusion_matrix":confusion_matrix(truth,pred,labels=range(4)).tolist(),"truth":truth,"pred":pred}


def train_severity():
    manifest=json.loads(SEVERITY_MANIFEST.read_text(encoding="utf-8")); cache_path=SEVERITY_MANIFEST.parent/"pixels.npy"
    if hash_file(cache_path)!=manifest["cache"]["sha256"]:raise ValueError("ACNE04 pixels cache hash mismatch")
    pixels=np.load(cache_path,mmap_mode="r",allow_pickle=False); lookup={r["id"]:r for r in manifest["records"]}
    output=BASE/"severity";output.mkdir(parents=True,exist_ok=True)
    summaries=[];all_hist=[]
    for fold,splits in enumerate(manifest["folds"]):
        foldout=output/f"fold-{fold}"
        if (foldout/"history.json").exists():raise FileExistsError(f"Severity fold {fold} exists; refusing overwrite")
        seed_all(SEED+fold);foldout.mkdir(parents=True,exist_ok=True)
        records={s:[lookup[i] for i in splits[s]] for s in ("train","valid","test")}
        train_ds=SeverityImages(pixels,records["train"],fold,True)
        train_ds.epoch=0
        val_loader=DataLoader(SeverityImages(pixels,records["valid"],fold),batch_size=32,shuffle=False,num_workers=4,pin_memory=True)
        test_loader=DataLoader(SeverityImages(pixels,records["test"],fold),batch_size=32,shuffle=False,num_workers=4,pin_memory=True)
        train_eval=DataLoader(SeverityImages(pixels,records["train"],fold),batch_size=32,shuffle=False,num_workers=0)
        gen=torch.Generator().manual_seed(SEED+fold)
        train_loader=DataLoader(train_ds,batch_size=32,shuffle=True,generator=gen,num_workers=4,pin_memory=True)
        model=LDLModel(pretrained=True).to(DEVICE)
        optimizer=torch.optim.SGD([p for p in model.parameters() if p.requires_grad],lr=.001,momentum=.9,weight_decay=.0005)
        scheduler=torch.optim.lr_scheduler.MultiStepLR(optimizer,milestones=[30,60,90],gamma=.5)
        history=[];best=(-1.,-float("inf"));best_f1=-1.;best_epoch=0;stale=0
        print(json.dumps({"task":"severity","fold":fold,"device":(torch.cuda.get_device_name(DEVICE) if DEVICE.type == "cuda" else "cpu"),"n":{k:len(v) for k,v in records.items()},"batch":32,"epochs":120},ensure_ascii=False),flush=True)
        for epoch in range(120):
            train_ds.epoch=epoch;model.train();tic=time.perf_counter();loss_sum=0.;seen=0
            for x,t,_,angles in train_loader:
                x,t=x.to(DEVICE,non_blocking=True),t.to(DEVICE)
                x=rotate_batch(x,angles)
                loss=ldl_loss(model(x),t)
                if not torch.isfinite(loss):raise ValueError("non-finite LDL loss")
                optimizer.zero_grad(set_to_none=True);loss.backward();optimizer.step();loss_sum+=float(loss.detach())*len(x);seen+=len(x)
            vm=severity_eval(model,val_loader);tm=severity_eval(model,train_eval)
            key=(vm["macro_f1"],-vm["mae"]);improved=key>best
            if improved:
                best,best_epoch=key,epoch+1
                torch.save({"state":model.cpu().state_dict(),"epoch":epoch+1},foldout/"best.pt");model.to(DEVICE)
            if vm["macro_f1"]>best_f1+1e-12:
                best_f1=vm["macro_f1"];stale=0
            else:
                stale+=1
            scheduler.step()
            row={"epoch":epoch+1,"train_loss":loss_sum/seen,"train_macro_f1":tm["macro_f1"],"train_accuracy":tm["accuracy"],
                 "valid_macro_f1":vm["macro_f1"],"valid_accuracy":vm["accuracy"],"valid_mae":vm["mae"],"selected":improved,
                 "patience_used":stale,"lr":optimizer.param_groups[0]["lr"],"seconds":time.perf_counter()-tic}
            history.append(row);write_json(foldout/"history.json",history);print(json.dumps({"fold":fold,**row}),flush=True)
            if stale>=12:
                print(f"[severity fold {fold}] early stop at epoch {epoch+1}; best epoch {best_epoch}",flush=True)
                break
        ck=torch.load(foldout/"best.pt",weights_only=True,map_location="cpu");model.load_state_dict(ck["state"]);model.to(DEVICE).eval()
        test_metrics=severity_eval(model,test_loader)
        result={"fold":fold,"selected_epoch":best_epoch,"test":{k:v for k,v in test_metrics.items() if k not in ("truth","pred")},"sizes":{k:len(v) for k,v in records.items()}}
        torch.save({"schema":"acne04-severity-mobilenet-ldl-v1","architecture":"MobileNetV3-Large ImageNet1K V2, 960→4 and 960→65","model_state":ck["state"],"fold":fold,"epoch":best_epoch,"metrics":result},foldout/"inference.pt")
        write_json(foldout/"summary.json",result);summaries.append(result);all_hist.append(history)
    return all_hist,summaries


def plot_results(binary_history,binary_summary,severity_hist,severity_summaries):
    figdir=BASE/"report"/"figures";figdir.mkdir(parents=True,exist_ok=True)
    fig,ax=plt.subplots(figsize=(8,5));e=[r["epoch"] for r in binary_history]
    ax.plot(e,[r["train_macro_f1"] for r in binary_history],label="Train")
    ax.plot(e,[r["valid_macro_f1"] for r in binary_history],label="Validation")
    ax.axvline(binary_summary["best_epoch"],color="black",ls="--",label=f"Selected epoch {binary_summary['best_epoch']}")
    ax.set(xlabel="Epoch",ylabel="Macro-F1",title="Acne presence: MobileNetV3-Large");ax.set_xticks(np.arange(0,max(e)+1,5));ax.grid(alpha=.25);ax.legend();fig.tight_layout();fig.savefig(figdir/"binary-learning-curves.png",dpi=160);plt.close(fig)
    fig,axes=plt.subplots(2,3,figsize=(15,8));
    for f,(ax,h) in enumerate(zip(axes.flat,severity_hist)):
        e=[r["epoch"] for r in h];ax.plot(e,[r["train_macro_f1"] for r in h],label="Train");ax.plot(e,[r["valid_macro_f1"] for r in h],label="Validation");ax.axvline(severity_summaries[f]["selected_epoch"],ls="--",color="black");ax.set(title=f"Fold {f}",xlabel="Epoch",ylabel="Macro-F1");ax.set_xticks(np.arange(0,121,10));ax.grid(alpha=.25)
    axes.flat[0].legend();axes.flat[-1].axis("off");fig.tight_layout();fig.savefig(figdir/"severity-learning-curves.png",dpi=160);plt.close(fig)


def report(binary_summary,severity_summaries):
    report_dir=BASE/"report";report_dir.mkdir(exist_ok=True)
    means={k:statistics.mean(s["test"][k] for s in severity_summaries) for k in ("accuracy","macro_f1","mae","count_mae")}
    sds={k:statistics.stdev(s["test"][k] for s in severity_summaries) for k in means}
    lines=["# 여드름 MobileNetV3-Large 학습 결과", "", "2026-10-30 | RTX 4070 Ti SUPER", "",
           "## 모델 설정", "", "- 이진 분류: batch 16, 최대 100 epoch, patience 10, 최고 validation Macro-F1 선택. 실제 Train 1,117 / Validation 243 / Test 238.",
           "- 심각도: ACNE04 LDL+SGD, batch 32, 최대 120 epoch, patience 12, 5-fold. Fold별 validation Macro-F1→MAE로 checkpoint 선택 후 test 평가.",
           "- 이진 학습 이미지의 분할은 근사 그룹 분할이며 인물 단위 독립성을 보장하지 않는다. 심각도는 기존 그룹 5-fold를 사용.", "",
           "## 성능", "", "### 이진 분류", "", "| 항목 | 값 |", "|---|---:|",
           f"| 선택 epoch | {binary_summary['best_epoch']} / {binary_summary['epochs_run']} |",
           f"| Test Accuracy | {binary_summary['test']['accuracy']:.4f} |",
           f"| Test Macro-F1 | {binary_summary['test']['macro_f1']:.4f} |",
           f"| Test AUROC | {binary_summary['test']['auroc']:.4f} |",
           f"| 정상 Recall | {binary_summary['test']['normal_recall']:.4f} |",
           f"| 여드름 Recall | {binary_summary['test']['acne_recall']:.4f} |", "",
           "### 심각도 5-fold", "", "| Fold | Epoch | Test Accuracy | Macro-F1 | Grade MAE | Count MAE |", "|---:|---:|---:|---:|---:|---:|"]
    for s in severity_summaries:
        m=s["test"];lines.append(f"| {s['fold']} | {s['selected_epoch']} | {m['accuracy']:.4f} | {m['macro_f1']:.4f} | {m['mae']:.4f} | {m['count_mae']:.4f} |")
    lines.append(f"| 평균 ± SD | — | {means['accuracy']:.4f} ± {sds['accuracy']:.4f} | {means['macro_f1']:.4f} ± {sds['macro_f1']:.4f} | {means['mae']:.4f} ± {sds['mae']:.4f} | {means['count_mae']:.4f} ± {sds['count_mae']:.4f} |")
    lines += ["", "## 학습 곡선", "", "![이진 학습 곡선](figures/binary-learning-curves.png)", "", "![심각도 5-fold 학습 곡선](figures/severity-learning-curves.png)", "",
              "## 제한", "", "이진 데이터는 합성 AI-Hub 자료만 사용했다. 심각도 모델은 등급 외에 병변 수 라벨로 학습하며, 사용자 앱으로 일반화된 성능을 의미하지 않는다. 두 모델의 데이터·목표·전처리·학습 예산이 달라 상호 우열 비교 대상이 아니다.", ""]
    (report_dir/"acne-mobilenet-training-report.md").write_text("\n".join(lines),encoding="utf-8")


def main():
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--stage",choices=("all","binary","severity"),default="all")
    parser.add_argument("--device", default="auto")
    args=parser.parse_args()
    global DEVICE
    DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu") if args.device == "auto" else torch.device(args.device)
    if DEVICE.type not in {"cpu", "cuda"} or (DEVICE.type == "cuda" and not torch.cuda.is_available()):
        raise ValueError("Requested device is unavailable; use auto, cpu, or cuda:N")
    torch.set_num_threads(4)
    if args.stage == "binary":
        train_binary();return
    if args.stage == "severity":
        train_severity()
        return
    else:
        binhist,binsum=train_binary()
    sevhist,sevsum=train_severity()
    plot_results(binhist,binsum,sevhist,sevsum)
    report(binsum,sevsum)
    write_json(BASE/"report"/"results.json",{"binary":binsum,"severity_folds":sevsum})
    print(f"REPORT: {BASE/'report'/'acne-mobilenet-training-report.md'}",flush=True)


if __name__=="__main__":main()
