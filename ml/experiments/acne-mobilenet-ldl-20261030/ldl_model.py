"""MobileNetV3-Large two-head backbone for the prior ACNE04 LDL recipe."""
import json
from pathlib import Path
import torch
from torch import nn
from torchvision.models import MobileNet_V3_Large_Weights,mobilenet_v3_large

class LDLModel(nn.Module):
 def __init__(self,pretrained=True):
  super().__init__();net=mobilenet_v3_large(weights=MobileNet_V3_Large_Weights.IMAGENET1K_V2 if pretrained else None)
  self.features=net.features;self.pool=net.avgpool;self.grade=nn.Linear(960,4);self.count=nn.Linear(960,65)
  for layer in (self.grade,self.count):nn.init.normal_(layer.weight,std=.001);nn.init.zeros_(layer.bias)
  for module in self.features.modules():
   if isinstance(module,nn.BatchNorm2d):module.requires_grad_(False)
 def train(self,mode=True):
  super().train(mode)
  if mode:
   for module in self.features.modules():
    if isinstance(module,nn.BatchNorm2d):module.eval()
  return self
 def forward(self,x):
  x=self.pool(self.features(x)).flatten(1);g=torch.softmax(self.grade(x),dim=1)+1e-4;c=torch.softmax(self.count(x),dim=1)+1e-4
  grouped=torch.stack([c[:,:5].sum(1),c[:,5:20].sum(1),c[:,20:50].sum(1),c[:,50:].sum(1)],dim=1)
  return g,c,grouped
if __name__=='__main__':
 if not torch.cuda.is_available():raise RuntimeError('CUDA unavailable')
 model=LDLModel().cuda();model.train();x=torch.zeros(2,3,224,224,device='cuda')
 with torch.no_grad():g,c,b=model(x)
 assert g.shape==(2,4) and c.shape==(2,65) and b.shape==(2,4)
 assert all(not m.training and not any(p.requires_grad for p in m.parameters()) for m in model.features.modules() if isinstance(m,nn.BatchNorm2d))
 result={'device':torch.cuda.get_device_name(0),'backbone':'MobileNetV3-Large ImageNet V2','head_grade':'960 -> 4','head_count':'960 -> 65','shapes':[list(g.shape),list(c.shape),list(b.shape)],'batch_norm':'statistics and affine frozen','training_started':False}
 (Path(__file__).resolve().parent/'ldl-preflight.json').write_text(json.dumps(result,indent=2),encoding='utf8');print(json.dumps(result))
