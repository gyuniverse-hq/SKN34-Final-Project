"""Export the fold-0 LDL checkpoint as the v4.1 caution-score module."""

import argparse
from pathlib import Path

import torch
from ldl_model import LDLModel


class CautionScore(torch.nn.Module):
    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, images):
        grade, _, count_grade = self.model(images)
        combined = (grade + count_grade) / 2
        return 1 - combined[:, 0] / combined.sum(dim=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkpoint', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    checkpoint = torch.load(args.checkpoint, map_location='cpu', weights_only=True)
    if checkpoint.get('fold') != 0:
        raise ValueError('v4.1 requires the preselected fold 0')
    model = LDLModel(pretrained=False)
    model.load_state_dict(checkpoint['model_state'], strict=True)
    model = CautionScore(model).eval()
    sample = torch.zeros(1, 3, 224, 224)
    with torch.inference_mode():
        traced = torch.jit.trace(model, sample)
        torch.testing.assert_close(traced(sample), model(sample))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    traced.save(str(args.output))


if __name__ == '__main__':
    main()
