"""CLIP ONNX local. Só baixa pesos/configuração; imagens nunca saem do PC."""
from __future__ import annotations
import hashlib
import json
import os
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

REPO = "Xenova/clip-vit-base-patch32"
PROMPTS = {
    "aniversario": ["a home video of a birthday party with a birthday cake and candles", "people celebrating a birthday with balloons and a cake"],
    "aves": ["a close up of green parrots and parakeets", "birds perched on branches or inside a cage"],
    "obra": ["a construction site with workers bricks scaffolding and unfinished walls", "a building being constructed or renovated"],
    "encontro_familiar": ["a family gathering at home with adults and children", "people sitting together and talking in a living room"],
    "outros_animais": ["a pet dog or cat in a home or garden", "a close up of a domestic animal"],
    "natureza": ["trees flowers and plants in a garden", "a natural landscape with trees sky and vegetation"],
    "passeio": ["people visiting a park beach or tourist attraction", "a street scene with cars houses and people walking"],
    "outros": ["the interior of a room with furniture and household objects", "a close up of an object recorded by a camcorder"],
    "indefinido": ["a blue screen with no video signal", "corrupted blurry television static with no recognizable subject"],
}
NAMES = {"aniversario": "aniversário", "aves": "aves", "obra": "obra ou reforma",
         "encontro_familiar": "encontro familiar", "outros_animais": "outros animais",
         "natureza": "natureza", "passeio": "passeio ou rua", "outros": "outros assuntos", "indefinido": "imagem indefinida"}


def download(url, target):
    temporary = target.with_suffix(target.suffix + ".download")
    with urllib.request.urlopen(url, timeout=60) as response, temporary.open("wb") as file:
        while data := response.read(1024 * 1024):
            file.write(data)
    temporary.replace(target)


class CLIPLocal:
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".cache"))) / "FuetosIA" / "clip"
        root.mkdir(parents=True, exist_ok=True)
        manifest = root / "modelo.json"
        if manifest.exists():
            revision = json.loads(manifest.read_text(encoding="utf-8"))["revision"]
        else:
            with urllib.request.urlopen(f"https://huggingface.co/api/models/{REPO}", timeout=30) as response:
                revision = json.load(response)["sha"]
            manifest.write_text(json.dumps({"repo": REPO, "revision": revision}), encoding="utf-8")
        paths = {}
        for name in ["tokenizer.json", "preprocessor_config.json", "onnx/text_model_quantized.onnx", "onnx/vision_model_quantized.onnx"]:
            target = root / Path(name).name
            if not target.exists():
                print(f"Baixando modelo local: {name}", flush=True)
                download(f"https://huggingface.co/{REPO}/resolve/{revision}/{name}", target)
            paths[name] = target
        self.digest = revision + hashlib.sha256(json.dumps(PROMPTS, sort_keys=True).encode()).hexdigest()[:12]
        config = json.loads(paths["preprocessor_config.json"].read_text(encoding="utf-8"))
        self.mean = np.array(config["image_mean"], dtype=np.float32).reshape(3, 1, 1)
        self.std = np.array(config["image_std"], dtype=np.float32).reshape(3, 1, 1)
        self.tokenizer = Tokenizer.from_file(str(paths["tokenizer.json"]))
        self.tokenizer.enable_truncation(max_length=77)
        self.tokenizer.enable_padding(length=77, pad_id=self.tokenizer.token_to_id("<|endoftext|>"), pad_token="<|endoftext|>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        self.vision = ort.InferenceSession(str(paths["onnx/vision_model_quantized.onnx"]), sess_options=options, providers=["CPUExecutionProvider"])
        self.text = ort.InferenceSession(str(paths["onnx/text_model_quantized.onnx"]), sess_options=options, providers=["CPUExecutionProvider"])
        categories = list(PROMPTS)
        texts = [text for category in categories for text in PROMPTS[category]]
        encodings = self.tokenizer.encode_batch(texts)
        available = {"input_ids": np.array([item.ids for item in encodings], dtype=np.int64),
                     "attention_mask": np.array([item.attention_mask for item in encodings], dtype=np.int64)}
        feeds = {item.name: available[item.name] for item in self.text.get_inputs()}
        embeddings = self.text.run(None, feeds)[0]
        embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
        self.categories = categories
        self.prototypes = []
        cursor = 0
        for category in categories:
            count = len(PROMPTS[category])
            vector = embeddings[cursor:cursor + count].mean(axis=0)
            self.prototypes.append(vector / np.linalg.norm(vector))
            cursor += count
        self.prototypes = np.array(self.prototypes)

    def classify(self, panel, count):
        images = []
        with Image.open(panel) as contact:
            for index in range(count):
                x, y = index % 3 * 320, index // 3 * 202 + 22
                frame = contact.crop((x, y, x + 320, y + 180)).convert("RGB")
                image = ImageOps.fit(frame, (224, 224), method=Image.Resampling.BICUBIC)
                pixels = np.asarray(image, dtype=np.float32).transpose(2, 0, 1) / 255
                images.append((pixels - self.mean) / self.std)
        vectors = []
        for offset in range(0, len(images), 2):
            batch = np.stack(images[offset:offset + 2]).astype(np.float32)
            output = self.vision.run(None, {self.vision.get_inputs()[0].name: batch})[0]
            output /= np.linalg.norm(output, axis=1, keepdims=True)
            vectors.extend(output)
        scores = np.array(vectors) @ self.prototypes.T
        means = scores.mean(axis=0)
        ranked = np.argsort(means)[::-1]
        winner = int(ranked[0])
        margin = float(means[winner] - means[ranked[1]])
        votes = np.bincount(scores.argmax(axis=1), minlength=len(self.categories))
        agreement = float(votes[winner] / count)
        confidence = "alta" if margin >= .025 and agreement >= .66 else "media" if margin >= .01 and agreement >= .5 else "baixa"
        second = int(np.argsort(votes)[-2])
        mixed = agreement < .66 and votes[second] >= max(2, count // 3)
        category = self.categories[winner]
        return {"categoria_principal": category,
                "descricao": f"Similaridade visual predominante com {NAMES[category]}. Sugestão para revisão.",
                "tags": [category], "confianca": confidence, "conteudo_misto": bool(mixed),
                "diagnostico": {"margem_relativa": margin, "concordancia_dos_quadros": agreement,
                                "alternativas": [{"categoria": self.categories[i], "similaridade": float(means[i])} for i in ranked[:3]]}}
