"""MobileNet model variants for two planned acne experiments; no training."""
import hashlib,json
from pathlib import Path
import torch
from torch import nn
from torchvision.models import mobilenet_v3_large,MobileNet_V3_Large_Weights

class AcneMobileNet(nn.Module):
 def __init__(self,task,pretrained=True):
  super().__init__()
  if task not in ('binary','severity'):raise ValueError('Unsupported task')
  self.task=task;self.network=mobilenet_v3_large(weights=MobileNet_V3_Large_Weights.IMAGENET1K_V2 if pretrained else None)
  # Binary follows the current MobileNet standard; severity retains the prior WCE head policy.
  if task=='severity':self.network.classifier[2]=nn.Identity()
  self.network.classifier[3]=nn.Linear(1280,1 if task=='binary' else 4);self.set_stage(True)
 def set_stage(self,head_only):
  self.network.requires_grad_(False)
  self.network.classifier.requires_grad_(True)
  if not head_only:
   self.network.features.requires_grad_(True)
  self.head_only=head_only;self.train(self.training)
 def train(self,mode=True):
  super().train(mode)
  if self.head_only:
   self.network.features.eval()
  return self
 def forward(self,x):return self.network(x)

def preflight():
 if not torch.cuda.is_available():raise RuntimeError('CUDA is required for preflight')
 device=torch.device('cuda');torch.set_num_threads(4);results={}
 for task,n in [('binary',1),('severity',4)]:
  model=AcneMobileNet(task).to(device);model.eval()
  with torch.inference_mode():y=model(torch.zeros(2,3,256,256,device=device))
  assert y.shape==(2,n) and torch.isfinite(y).all()
  model.set_stage(True);head_only=sum(x.numel() for x in model.parameters() if x.requires_grad)
  model.set_stage(False);finetune=sum(x.numel() for x in model.parameters() if x.requires_grad)
  results[task]={'output_shape':list(y.shape),'head_only_parameters':head_only,'finetune_parameters':finetune,'total_parameters':sum(x.numel() for x in model.parameters()),'head':'960 -> 1280 -> Hardswish -> '+str(n),'dropout':.2 if task=='binary' else 0,'finetune_scope':'all features and classifier'}
 file=Path(torch.hub.get_dir())/'checkpoints/mobilenet_v3_large-5c1a4163.pth';results['pretrained_sha256']=hashlib.sha256(file.read_bytes()).hexdigest();results['device']=torch.cuda.get_device_name(device);results['training_started']=False
 (Path(__file__).resolve().parent/'preflight.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf8');print(json.dumps(results,ensure_ascii=False))
if __name__=='__main__':preflight()
