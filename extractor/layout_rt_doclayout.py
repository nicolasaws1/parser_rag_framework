# -*- coding: utf-8 -*-
"""RT-DocLayout (PP-DocLayoutV3) como modelo de layout do Docling.

RT-DocLayout é o nome do artigo (Cui et al., PaddlePaddle/Baidu, arXiv
2606.23344, junho de 2026); PP-DocLayoutV3 é o nome do mesmo modelo no
PaddleOCR. RT-DETR com cabeça de máscara e de ordem de leitura, 33 M de
parâmetros, Apache-2.0. No artigo, com o mesmo reconhecedor, sobe o OmniDocBench
v1.5 de 87,29 (DocLayout-YOLO) para 94,50.

O Docling já roda modelos de layout do `transformers` (o Heron, padrão dele,
também é RT-DETR), e o PP-DocLayoutV3 tem versão oficial nesse formato. O que
não encaixa são os nomes: o Docling converte o rótulo do modelo para a classe
dele pelo nome (`chart` -> CHART) e para com erro se o nome não existir. Aqui o
mapa de rótulos é traduzido para as classes que o pós-processamento do Docling
conhece; o resto do Docling (células de texto, tabelas, ordem de leitura) não
muda.

Precisa de transformers>=5.1 (o Chandra já pede 5.2) e de um Docling com
`LayoutObjectDetectionOptions` (testado no 2.156).
"""
from __future__ import annotations

REPO = "PaddlePaddle/PP-DocLayoutV3_safetensors"
# revisão fixa: a mesma rodada sempre usa os mesmos pesos (main em 30/09/2026)
REVISAO = "e4f489dc536556fc1be02b973ba06756e0d4a2ac"

# rótulo do PP-DocLayoutV3 -> classe do Docling. Só classes que o pós-processador
# do Docling trata (as outras, como CHART e REFERENCE, derrubam a conversão).
# Gráfico vira figura: no híbrido, figura e gráfico seguem pelo YOLO + Chandra.
PP_PARA_DOCLING = {
    "abstract": "text",
    "algorithm": "code",
    "aside_text": "text",
    "chart": "picture",
    "content": "document_index",
    "doc_title": "title",
    "figure_title": "caption",
    "footer": "page_footer",
    "footnote": "footnote",
    "formula": "formula",
    "formula_number": "text",
    "header": "page_header",
    "image": "picture",
    "number": "page_footer",        # número de página
    "paragraph_title": "section_header",
    "reference": "text",
    "reference_content": "text",
    "seal": "picture",
    "table": "table",
    "text": "text",
    "vision_footnote": "footnote",
}
# nomes que só o PP-DocLayoutV3 usa: é por eles que o mapa sabe de qual modelo é
_SO_DO_PP = {"paragraph_title", "doc_title", "figure_title", "aside_text",
             "reference_content", "vision_footnote", "formula_number"}


def _traduzir_rotulos() -> None:
    """Ensina o Docling a ler os rótulos do PP-DocLayoutV3. Outros modelos
    (o Heron) seguem pelo caminho original."""
    from docling.models.stages.layout.layout_object_detection_model import (
        LayoutObjectDetectionModel,
    )
    from docling_core.types.doc import DocItemLabel

    if getattr(LayoutObjectDetectionModel, "_sb100_rt_doclayout", False):
        return
    original = LayoutObjectDetectionModel._build_label_map

    def _build_label_map(self):
        nomes = self.engine.get_label_mapping()
        if not set(nomes.values()) & _SO_DO_PP:
            return original(self)
        fora = {}
        for i, nome in nomes.items():
            alvo = PP_PARA_DOCLING.get(nome)
            if alvo is None:
                raise RuntimeError(f"rótulo {nome!r} do PP-DocLayoutV3 sem tradução para o Docling")
            fora[i] = DocItemLabel[alvo.upper()]
        return fora

    LayoutObjectDetectionModel._build_label_map = _build_label_map
    LayoutObjectDetectionModel._sb100_rt_doclayout = True


def opcoes_layout():
    """`layout_options` do PdfPipelineOptions com o RT-DocLayout."""
    from docling.datamodel.object_detection_engine_options import (
        TransformersObjectDetectionEngineOptions,
    )
    from docling.datamodel.pipeline_options import LayoutObjectDetectionOptions
    from docling.datamodel.stage_model_specs import ObjectDetectionModelSpec

    _traduzir_rotulos()
    return LayoutObjectDetectionOptions(
        model_spec=ObjectDetectionModelSpec(name="rt_doclayout_pp_doclayoutv3",
                                            repo_id=REPO, revision=REVISAO),
        # torch.compile não foi testado com este modelo; sem ele é o caminho seguro
        engine_options=TransformersObjectDetectionEngineOptions(compile_model=False),
    )
