![ComfyGizmos](docs/banner.jpg)

# ComfyGizmos

ComfyUI workflows as Nuke nodes. Connect a plate, press **Render in ComfyUI**,
and the node's output becomes the result. ComfyUI only has to be running in
the background, so you never leave Nuke.

The node talks to ComfyUI's HTTP API directly. The Nuke side is pure Python
(stdlib only).

## Gizmos

They are under **Nodes > ComfyUI**, except Fal Upscale, which is under
**Nodes > FalGizmos** and runs without ComfyUI.

**Edit a frame**

| Node | Does | Frames | Output |
|---|---|---|---|
| **Qwen Image Edit** | Edits one frame from a text prompt, with up to 3 reference images (Qwen-Image 2.1) | single | ACES2065-1 |
| **Qwen Image Edit (Turbo)** | Same, with the fixed 8-step Turbo model | single | ACES2065-1 |
| **Qwen Outpaint** | Extends the frame out to a box you drag in the viewer, or to a 16:9 / 9:16 / 1:1 preset (Outpaint LoRA) | single | ACES2065-1, the bigger canvas |
| **Qwen Remove Background** | Removes the background and returns RGBA | single | ACES2065-1 + alpha |
| **Qwen Light Blend** | Relights an object pasted into the plate so it sits in the scene: light, highlights, contact shadow | single | ACES2065-1 |
| **Qwen Outfit Swap** | Dresses the person in the plate in the outfit from a second image | single | ACES2065-1 |
| **Flux 3 Klein Edit** | Edits one frame from a text prompt, with up to 3 reference images and 4 area boxes (FLUX 3 Image Klein, base model) | single | ACES2065-1 |
| **Flux 3 Klein Edit (Distilled)** | Same, with the faster step-distilled model | single | ACES2065-1 |
| **Nano Banana 2** | Edits one frame from a text prompt, with up to 5 reference images, or makes a new image when no plate is connected (Gemini 3.1 Flash Image on Google Vertex AI; paid per render) | single | ACES2065-1 |
| **Nano Banana Pro** | Same, with Gemini 3 Pro Image (costs more per render) | single | ACES2065-1 |
| **Nano Banana 3** | Edits one frame from a text prompt with up to 13 reference images, or: draws a new element with real alpha, splits the frame into a clean background + transparent layers, edits only inside a mask, or upscales to 2K / 4K / 8K (Gemini Nano Banana 3 on Vertex AI; paid per render) | single | ACES2065-1 + alpha |
| **MiniMax H3 Image** | Edits one frame from a text prompt, with up to 3 reference images, or makes a new image when no plate is connected | single | ACES2065-1 |
| **Ideogram 4.6 Edit** | Edits one frame from a text prompt, with up to 3 reference images, and puts back from the plate whatever barely changed (snapback); optional mask of what to always keep. Makes a new image when no plate is connected. Non-commercial licence | single | ACES2065-1 |

**New images**

| Node | Does | Frames | Output |
|---|---|---|---|
| **Qwen Text to Image** | A new image from a text prompt; no inputs (Qwen-Image 2.1) | one image | ACES2065-1 |
| **Qwen Text to Image (Turbo)** | Same, with the fixed 8-step Turbo model | one image | ACES2065-1 |

Nano Banana 2, Pro and 3, MiniMax H3 Image and Ideogram 4.6 Edit also do text to image: see above.

The [Blender add-on](#comfy-gizmos-addon-blender) also has **Comfy Tatami**, which turns a texture image or a
text prompt into a PBR material.

**Video**

| Node | Does | Frames | Output |
|---|---|---|---|
| **MiniMax H3 Image to Video** | A new clip from a start frame, and optionally an end frame | from one frame | ACES2065-1, H3's own size |
| **MiniMax FastH3 Image to Video** | Same, with the 8-step FastH3 model: faster, a little less detail | from one frame | ACES2065-1, H3's own size |
| **MiniMax H3 Reference to Video** | A new clip from up to 3 reference videos (motion, camera) and 9 pictures (identity, style) named in the prompt | range, up to 360 | ACES2065-1, H3's own size |
| **MiniMax H3 VFX Edit** | The same take back with only the prompted change: add, remove or replace (VFX Edit LoRAs) | range, up to 362 | ACES2065-1 |
| **Veo 3.1 Image to Video** | A new clip from a start frame, and optionally an end frame (Google Vertex AI; paid per render) | from one frame | ACES2065-1, Veo's own size |
| **Veo 3.1 Reference to Video** | A new clip that keeps the look of up to 3 reference pictures (Vertex AI; paid per render) | from one frame | ACES2065-1, Veo's own size |
| **LTX 2.5 I2V HDR** | A new HDR clip from one HDR frame (LTX-2.5 Native HDR, two stages) | from one frame | ACES2065-1 |
| **LTX Refine** | Re-renders a frame range at a bigger output size, with new detail (LTX-2.5 Tiled Fusion + Refine Details IC-LoRA) | range, up to 241 | ACES2065-1, the size you pick |
| **LTX Layout to Render** | Turns a clay or playblast layout clip into a finished shot, following its camera and movement, with the look from an art-directed first frame and optional mid and last frames (LTX-2.5 Layout to Render IC-LoRA, two stages) | range, up to 241 | ACES2065-1, the layout's size |
| **LTX Outpaint** | Extends a clip beyond its frame to a box you drag in the viewer, or to a 16:9 / 9:16 / 1:1 preset (LTX-2.5 In/Outpainting IC-LoRA, two stages) | range, up to 241 | ACES2065-1, the bigger canvas in plate pixels (Bring in output: just the Read) |

**Upscale**

| Node | Does | Frames | Output |
|---|---|---|---|
| **Kandinsky Image SR** | Upscales one frame x2 or x4, or cleans it up at the same size, inventing as much detail as **creativity** allows (Kandinsky ImageSR 2.0, one diffusion step per tile) | single | ACES2065-1, upscaled |
| **Kandinsky Video SR** | Upscales a frame range x2 or x4, consistent over time (Kandinsky 6.0 Video SR 2.0) | range, up to 361 | ACES2065-1, upscaled |
| **Fal Upscale** | Upscales one frame on fal.ai with the model you pick: Topaz Precision, Topaz Generative, Bria Upscale Exact, Crystal or Recraft Crisp (paid per render, no ComfyUI needed) | single | 8-bit PNG, upscaled |

**Mattes, HDR and data passes**

| Node | Does | Frames | Output |
|---|---|---|---|
| **LTX Alpha Gen** | Alpha matte from a plate, or from a cropped area of it (LTX-2.5 Alpha Gen IC-LoRA) | range, up to 145 | ACEScg-labelled matte |
| **LTX SDR to HDR** | SDR plate to scene-linear HDR (LTX-2.5 IC-LoRA) | range, up to 241 | ACES2065-1 |
| **LTX SDR to HDR (Tiled)** | Same, two stages with a latent x2 upscale | range, up to 241 | ACES2065-1, upscaled |
| **DSINE Normals** | Camera-space surface normals | single | raw EXR, decoded to -1..1 in the node |
| **NormalCrafter** | Camera-space surface normals for a frame range, softer than DSINE but with less flicker | range, up to 300 | raw EXR, decoded to -1..1 in the node |
| **VDA Depth** | Temporally consistent relative depth (Video Depth Anything Large) | range, up to 300 | raw 32-bit EXR |
| **Depth Pro 2** | Temporally consistent metric depth in metres, with the focal length estimated or given (Apple Depth Pro 2). Non-commercial licence | range, up to 300 | raw 32-bit EXR |

**Text**

| Node | Does | Frames | Output |
|---|---|---|---|
| **Gemini 3.1 Pro** | Answers a prompt about a frame, a frame range (sent as video) or nothing; text only, the plate passes through (Vertex AI; paid per run) | frame / range / none | text reply |

## Licences

Each gizmo's **How to use** tab ends with the licence of its model as it
stood when checked (2026-11). In short: Qwen-Image 2.1 is research or
evaluation only; MiniMax H3 (the video gizmos) isn't authorised in the US, EU,
UK or South Korea; MiniMax H3 Image has its own licence and needs MiniMax's
written permission above $1M annual revenue or for hosted services;
NormalCrafter is Apache-2.0 but runs on Stable Video Diffusion XT (Stability
AI Community License, free under $1M); VDA Large is non-commercial; LTX-2.x is free under $10M annual
revenue; Ideogram 4.6 (checked 2026-12) is non-commercial, research and
personal use only; the Kandinsky upscalers are MIT (Image SR uses the
FLUX.1-schnell VAE, Apache-2.0); Depth Pro 2's weights are for non-commercial
research only (Apple Machine Learning Research Model license); Comfy Tatami and
its Qwen-Image-Edit 2509 are Apache-2.0, but its text mode uses MiniMax H3 Image; the Google nodes follow Google's API terms, and Fal
Upscale fal's terms and those of the model you pick. Check the current terms before paid work.

## Requirements

**Nuke** 14 or later (tested on NukeX 14.1, Python 3.9).

**ComfyUI** running locally (default `http://127.0.0.1:8188`) with
[ComfyUI-OCIO](https://github.com/SlavaSexton/ComfyUI-OCIO). Every gizmo
loads and writes through its OCIO Read and OCIO Write, using an ACES 1.2
config by default.

**ComfyUI v0.41.0 or newer.** Several models' nodes are part of ComfyUI
itself, so an older ComfyUI reports them as missing custom nodes, for example
`Node 'Qwen Image 2.1 Cache' not found`. Comfy Tatami needs v0.49.0, Ideogram 4.6 Edit v0.48.0,
MiniMax H3 Image v0.45.0 (built and used on v0.46.1), the Flux 3 Klein gizmos v0.41.0,
the Qwen gizmos v0.37.0 and the other MiniMax H3 gizmos v0.34.0. To fix the error,
update ComfyUI and restart it; installing a custom node won't help.

Kandinsky Image SR's node pack needs newer Python packages than ComfyUI
ships: diffusers 0.41+, transformers 5.20+ and huggingface_hub 1.32+. The
installer upgrades them in ComfyUI's Python, which affects every other node pack too.

**Graphics card.** The installer offers two model sizes:

- **Full**: the models the workflows were built with, for 32 GB cards
  (RTX 5090).
- **Medium**: smaller official quantisations of the big models from the same
  Hugging Face repos, for about 24 GB cards (RTX 4090, 3090): int8 instead of
  bf16 for LTX-2.5 and its Gemma encoders, w4a8 Qwen encoders, w6a8
  MiniMax H3 models, and a w4a8 MiniMax H3 Image model with a 9B prompt
  enhancer instead of 27B (neither tried yet). Expect a little less detail than Full.

The MiniMax H3 text encoder is NVFP4, which runs fast only on RTX 50 series
cards; on older cards the installer uses its int8 version instead (bigger, so
ComfyUI moves part of it to system RAM).

Download size per family, everything ticked:

| Family | Full | Medium |
|---|---|---|
| LTX-2.5 | 88 GB | 51 GB |
| Qwen-Image 2.1 | 44 GB | 36 GB |
| MiniMax H3 | 88 GB | 78 GB (90 GB on cards older than RTX 50) |
| MiniMax H3 Image | 55 GB (16 GB of it shared with MiniMax H3) | 37 GB (48 GB on cards older than RTX 50) |
| Flux 3 Klein | 24 GB | 24 GB |
| Ideogram 4.6 | 20 GB (the 9 GB Qwen3-VL 8B encoder and the Flux 2 VAE shared with others) | 17 GB |
| Google (Vertex AI), fal.ai | none | none |
| Depth and normals | downloaded by their packs | downloaded by their packs |
| Kandinsky upscalers | 17 GB for Video SR; Image SR downloads its 8 GB itself on first use | the same |
| Depth Pro 2 | 3.6 GB | 3.6 GB |
| Comfy Tatami (Blender) | 68 GB (38 GB of it for text mode, shared with MiniMax H3 Image) | smaller: text mode uses H3 Image's Medium model |

Per gizmo (the installer works this out for you; the files are the Full ones):

| Gizmo | Node packs | Models (ComfyUI `models/` folder) |
|---|---|---|
| LTX Alpha Gen | [ComfyUI-LTXVideo](https://github.com/Lightricks/ComfyUI-LTXVideo), `ltx_plate_tools` (this repo) | `diffusion_models/ltx-2.5-22b-distilled-transformer-bf16.safetensors`, `loras/ltx-2.5-22b-ic-lora-alpha-gen-0.9.safetensors`, `vae/ltx-2.5-video-vae-bf16.safetensors`, `vae/ltx-2.5-audio-vae-bf16.safetensors`, `text_encoders/gemma4-12b-with-proj-ltx-2.5-bf16.safetensors`, `text_encoders/gemma4_e2b_it_bf16.safetensors` |
| LTX SDR to HDR | ComfyUI-LTXVideo, `ltx_plate_tools` | the LTX-2.5 transformer and VAEs above, `loras/ltx-2.5-22b-ic-lora-sdr-to-hdr-1.0.safetensors`, `embeddings/ltx-2.5-22b-ic-lora-sdr-to-hdr-scene-emb.safetensors` |
| LTX SDR to HDR (Tiled) | ComfyUI-LTXVideo, `ltx_plate_tools` | as above, plus `latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors` |
| LTX 2.5 I2V HDR | ComfyUI-LTXVideo | the LTX-2.5 transformer, VAEs and text encoders above, plus the x2 latent upscaler |
| LTX Refine | ComfyUI-LTXVideo, `ltx_plate_tools`, `audio_fallback` (this repo) | the LTX-2.5 transformer, VAEs and text encoders above, `loras/ltx-2.5-22b-ic-lora-refine-details-1.0.safetensors` |
| LTX Layout to Render | ComfyUI-LTXVideo, `ltx_plate_tools` | the LTX-2.5 transformer, VAEs, Gemma encoder and x2 latent upscaler above, `loras/ltx-2.5-22b-ic-lora-layout-to-render-1.0.safetensors` |
| LTX Outpaint | ComfyUI-LTXVideo, `ltx_plate_tools` | the LTX-2.5 transformer, VAEs, Gemma encoders and x2 latent upscaler above, `loras/ltx-2.3-22b-ic-lora-in-outpainting-0.9.safetensors` from [Lightricks/LTX-2.3-22b-IC-LoRA-In-Outpainting](https://huggingface.co/Lightricks/LTX-2.3-22b-IC-LoRA-In-Outpainting) |
| Qwen Image Edit | `ltx_plate_tools` | `diffusion_models/qwen_image_2.1_int8_convrot.safetensors`, `vae/qwen_image_2.1_vae_bf16.safetensors`, `text_encoders/qwen3vl_8b_int8_convrot.safetensors`, `text_encoders/qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors` (prompt enhancer) |
| Qwen Image Edit (Turbo) | `ltx_plate_tools` | as above, with `diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors` |
| Qwen Text to Image (+ Turbo) | none beyond ComfyUI-OCIO | the Qwen-Image 2.1 (or Turbo) model, VAE and `qwen3vl_8b` encoder above, with the text-to-image enhancer `text_encoders/qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors` |
| Qwen Outpaint | `ltx_plate_tools` | the Qwen-Image 2.1 model, VAE and `qwen3vl_8b` encoder, `loras/qwen-image-2.1-outpaint-v2.safetensors` |
| Qwen Remove Background | `ltx_plate_tools` | as Outpaint, with `loras/qwen-image-2.1-consistency.safetensors` |
| Qwen Light Blend | `ltx_plate_tools` | as Outpaint, with `loras/Qwenimag21_c2-st2000.safetensors` from [RunningHubAI](https://huggingface.co/RunningHubAI/rh-qwen-image-2.1-lora-2104918997757157378) |
| Qwen Outfit Swap | `ltx_plate_tools` | as Outpaint, with `loras/qwen-image-2.1-outfit-swap.safetensors` |
| MiniMax H3 Image to Video | [MiniMax-H3-Prompt-Rewriter-ComfyUI](https://github.com/pytraveler/MiniMax-H3-Prompt-Rewriter-ComfyUI) (prompt enhancer; the H3 nodes are part of ComfyUI) | `unet/minimax_h3_fl2va_pruned_int8_convrot.safetensors`, `loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`, `vae/minimax_h3_video_vae_int8_convrot.safetensors`, `clip/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` |
| MiniMax FastH3 Image to Video | MiniMax-H3-Prompt-Rewriter-ComfyUI | `diffusion_models/fastvideo_fasth3_8step_v2_pruned_int8_convrot.safetensors`, plus the H3 VAE and encoder above |
| MiniMax H3 Reference to Video | MiniMax-H3-Prompt-Rewriter-ComfyUI | `unet/minimax_h3_ref2va_pruned_int8_convrot.safetensors`, `loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`, plus the H3 VAE and encoder above |
| MiniMax H3 VFX Edit | none beyond ComfyUI-OCIO | the Reference to Video model and turbo LoRA above, `vae/minimax_h3_audio_vae_fp32.safetensors`, and `loras/minimax_h3_vfx_edit_v1.0_r128_ffp.safetensors` from [Alissonerdx/Minimax-H3-ComfyUI](https://huggingface.co/Alissonerdx/Minimax-H3-ComfyUI) |
| MiniMax H3 Image | none beyond ComfyUI-OCIO (the H3 nodes are part of ComfyUI) | `diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors`, `vae/minimax_h3_image_vae_fp16.safetensors`, `text_encoders/qwen3.8_27b_minimax_h3_image_pe_w4a8_gptq.safetensors` (prompt enhancer) from [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image), plus the H3 encoder above |
| DSINE Normals | [comfyui_controlnet_aux](https://github.com/Fannovel16/comfyui_controlnet_aux) | DSINE (downloaded by the pack on first use) |
| NormalCrafter | [ComfyUI-NormalCrafterWrapper](https://github.com/AIWarper/ComfyUI-NormalCrafterWrapper) | NormalCrafter (4.2 GB) and parts of Stable Video Diffusion XT (1.2 GB), downloaded by the pack on first use. SVD-XT is gated: accept its licence on Hugging Face and log in on that machine first |
| VDA Depth | [ComfyUI-Video-Depth-Anything](https://github.com/yuvraj108c/ComfyUI-Video-Depth-Anything) | `videodepthanything/video_depth_anything_vitl.pth` (downloaded by the pack on first use) |
| Flux 3 Klein Edit | `ltx_plate_tools` (the Flux nodes are part of ComfyUI) | `diffusion_models/flux3_image_klein_base_int8_convrot.safetensors`, `vae/flux2-vae.safetensors`, `text_encoders/qwen3vl_4b_int8_convrot.safetensors`, `text_encoders/qwen3.5_9b_flux3_prompt_upsampler_w4a8.safetensors` (prompt upsampler), from [black-forest-labs/flux-3-image-klein-comfy](https://huggingface.co/black-forest-labs/flux-3-image-klein-comfy) |
| Flux 3 Klein Edit (Distilled) | `ltx_plate_tools` | as above, with `diffusion_models/flux3_image_klein_sd_int8_convrot.safetensors` |
| Nano Banana 2, Nano Banana Pro, Veo 3.1 (both), Gemini 3.1 Pro | [comfyui-google-genmedia-custom-nodes](https://github.com/GoogleCloudPlatform/comfyui-google-genmedia-custom-nodes), `ltx_plate_tools` | none local: they call Vertex AI. You need a Google Cloud project with Vertex AI enabled, signed in with `gcloud auth application-default login` |
| Nano Banana 3 | `ltx_plate_tools` (its own Vertex AI node), plus comfyui-google-genmedia-custom-nodes for the `google-auth` Python package | none local; the same Google Cloud sign-in as above |
| Ideogram 4.6 Edit | none beyond ComfyUI-OCIO and `ltx_plate_tools` (the Ideogram nodes are part of ComfyUI) | `diffusion_models/ideogram_4.6_int8_convrot.safetensors`, `loras/qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16.safetensors` (Magic Prompt) from [ideogram-ai/Ideogram-4.6-dev-Comfy](https://huggingface.co/ideogram-ai/Ideogram-4.6-dev-Comfy), plus `text_encoders/qwen3vl_8b_int8_convrot.safetensors` and `vae/flux2-vae.safetensors` above |
| Kandinsky Image SR | [kandinsky-image-sr](https://github.com/kandinskylab/kandinsky-image-sr) (the whole repo is the pack) | none in `models/`: the node downloads [kandinskylab/Kandinsky-ImageSR-2.0](https://huggingface.co/kandinskylab/Kandinsky-ImageSR-2.0) (8 GB) into the Hugging Face cache on first use |
| Kandinsky Video SR | [kandinsky-video-sr](https://github.com/kandinskylab/kandinsky-video-sr) (its `comfyui` folder, installed as `kandinsky6-sr`), `ltx_plate_tools` | the whole [Kandinsky-6.0-VSR-2.0-distilled2steps-Diffusers](https://huggingface.co/kandinskylab/Kandinsky-6.0-VSR-2.0-distilled2steps-Diffusers) bundle (17 GB) in `diffusion_models/Kandinsky-6.0-VSR-2.0-distilled2steps-Diffusers/`: the transformer, VAE and latent upscaler weights with their `config.json` files, `model_index.json` and `scheduler/` |
| Depth Pro 2 | `ltx_plate_tools` (its Depth Pro 2 node) and Apple's [depth_pro_2](https://github.com/apple-aiml-research/ml-depth-pro-2) Python package | `depthpro2/depthpro2-h.safetensors` from [apple/DepthPro2-H](https://huggingface.co/apple/DepthPro2-H) and `depthpro2/depthpro2-focal.safetensors` from [apple/DepthPro2-focal](https://huggingface.co/apple/DepthPro2-focal) (both saved as `model.safetensors` there). The lighter L / B / S models are optional: download them by hand as `depthpro2-l/-b/-s.safetensors` |
| Comfy Tatami (Blender) | none beyond ComfyUI-OCIO (its nodes are part of ComfyUI) | `diffusion_models/qwen_image_edit_2509_fp8_e4m3fn.safetensors` from [Comfy-Org/Qwen-Image-Edit](https://huggingface.co/Comfy-Org/Qwen-Image-Edit); the five `loras/comfy_tatami_*.safetensors`, three `embeddings/marigold_v2_*_conditioning.safetensors` and three `vae/marigold_v2_*_vae.safetensors` from [Comfy-Org/Comfy-Tatami](https://huggingface.co/Comfy-Org/Comfy-Tatami); for text mode also MiniMax H3 Image's diffusion model, VAE and text encoder above |
| Fal Upscale | nothing in ComfyUI: Nuke calls fal.ai itself | none local. You need your own [fal.ai](https://fal.ai) account and its key in the `FAL_KEY` environment variable on the machine that runs Nuke (see [Gizmo notes](#gizmo-notes)) |

The Lightricks (LTX-2.5), Flux 3 Klein and Ideogram 4.6 repos on Hugging Face are gated:
accept their licence on the model page while signed in, and give the installer
a [Hugging Face token](https://huggingface.co/settings/tokens). ComfyUI only
lists `embeddings/` at startup, so restart it after adding the scene
embedding.

## Install

1. Download this repo (**Code > Download ZIP**, or `git clone`) and unzip it.
2. Double-click **`install.bat`** (Windows) or **`install.command`** (macOS,
   Linux). It opens the installer with the Python inside Nuke, so you don't
   need your own Python. It uses the newest Nuke it finds; to pick one, run
   `install.bat "C:\Program Files\Nuke15.1v5\python.exe"`.
3. In the installer:
   - Check the **ComfyUI folder** (the one with `custom_nodes` and `models`)
     and **ComfyUI's Python**. Both are found for you when ComfyUI is running
     or in a usual place. It warns if ComfyUI is too old.
   - Pick the **model size**. It suggests one from your graphics card.
   - Untick the gizmos you don't want. Each line shows what it is missing and
     its download size, with the total at the bottom (files shared by several
     gizmos counted once).
   - For gated models, paste a Hugging Face token. It isn't saved.
   - Press **Install**.
4. Restart ComfyUI and Nuke, then run **Nodes > ComfyUI > Check setup...**.

The installer:

- copies this repo's two ComfyUI node packs into `custom_nodes`:
  `ltx_plate_tools` (Plate Prep and Restore, Plate Aspect Pad, Veo Video
  Frames, Outpaint Canvas and Restore, Nano Banana 3 on Vertex AI, fal API
  Call and Depth Pro 2) and `audio_fallback` (the silent audio track LTX
  Refine needs), then pip-installs what they need (Apple's `depth_pro_2`
  package);
- clones the other node packs the ticked gizmos need and installs their
  Python requirements with ComfyUI's own Python (uses `git` if you have it,
  else downloads the zip);
- downloads the missing models from Hugging Face into ComfyUI's `models`
  folders, under the file names the workflows use. Files you already have, in
  any sub-folder, are skipped, and a cancelled download carries on where it
  stopped next time;
- copies the gizmos to `~/.nuke/python` (or the folder you pick) and adds
  the lines that load them to `~/.nuke/menu.py`, after backing it up. Run it
  again to update: it replaces its own lines;
- saves the model size and the ticked gizmos in
  `~/.nuke/comfygizmos_prefs.json`. Only the ticked gizmos appear in the menu.

To update, download the repo again and run the installer again. Gizmos added
since your last install are marked new and ticked; only what is missing is
downloaded, and the gizmos and their `menu.py` lines are replaced, not
doubled. Node packs you already have aren't updated: update those with
ComfyUI-Manager or `git pull`. Run it again any time to add gizmos or change
the model size. Unticking a gizmo hides it from the menu but never deletes
models.

**Check setup** asks the running ComfyUI what it has, and lists for each
gizmo the node packs and model files still missing, with download links. It
also flags a ComfyUI that is too old, an OCIO config without ACES, and NVFP4
models on a card older than RTX 50.

**By hand**, without the installer:

1. Copy `comfyui_nodes/ltx_plate_tools` and `comfyui_nodes/audio_fallback`
   into `ComfyUI/custom_nodes/`, install the node packs and models in the
   Requirements table, and restart ComfyUI.
2. Run `python install.py`. It copies `comfygizmos` to `~/.nuke/python/`, or
   pass another folder on your Nuke plugin path.
3. Add to `menu.py`, then restart Nuke:

   ```python
   try:
       import comfygizmos
       comfygizmos.register_menu()   # Nodes > ComfyUI > one entry per workflow
   except Exception as _err:
       nuke.tprint('comfygizmos failed to load: %s' % _err)
   ```

After an update, existing nodes in a script keep working only if the
workflow's knobs haven't changed; if a render reports a missing knob, make a
new node. Nodes made as **LTX Upscale** open as LTX Refine.

## Use

Create the node from **Nodes > ComfyUI** (or Tab), fill in **Name** if
needed, and press **Render in ComfyUI**. With a node selected, the gizmo is
connected to it and inserted into the pipe below it, like any Nuke node. The
render runs in the background and **status** reports progress (loading
models, sampling with its step count, decoding, then the EXR frames written so
far), so Nuke stays usable. Each node has a **How to use** tab with notes for that gizmo; you can
edit them.

### Inputs

The **input** (or source) is whatever is connected to the gizmo. Reference
inputs (`ref`, `last`, `outfit`, `picture`, ...) count as inputs too.

- **A plain Read**, connected straight in with no frame offset, is sent to
  ComfyUI as it is. Nothing is rendered.
- **Anything else** (a Grade, Merge, Crop, ...) is rendered to EXR first,
  into the `sources` folder, and that render is sent.
- **Nothing**: the Qwen Text to Image gizmos have no input, and Nano Banana 2,
  Pro and 3, MiniMax H3 Image and Ideogram 4.6 Edit make a new image when
  their plate is left unconnected.
- **mask** (Nano Banana 3, Ideogram 4.6 Edit): an optional matte arrow, input
  1, before the refs. Its alpha travels with the plate (rendered to
  `sources/` as RGBA, cropped with it); Nano Banana 3 uses it in **mask
  edit** mode, Ideogram as the area snapback always keeps.

### Name

**Name**, at the top, names everything the node writes. It's required unless
the input is a plain Read; with a plain Read and Name left empty, the plate's
file name is used. With no input, an empty Name becomes `Prompt`. Gemini 3.1
Pro starts with Name `Chat`, so it can run without anything typed.

The gizmo part of the name is fixed per gizmo: `LTXAlpha`, `LTXHDR`,
`LTXHDRTiled`, `LTXI2VHDR`, `LTXRefine`, `LTXRender`, `LTXOutpaint`, `QwenEdit`, `QwenEditTurbo`,
`QwenT2I`, `QwenT2ITurbo`, `QwenOutpaint`, `QwenBGRemove`, `QwenLightBlend`,
`QwenOutfit`, `Flux3Klein`, `Flux3KleinDistilled`, `NanoBanana2`,
`NanoBananaPro`, `NanoBanana3`, `MiniMaxH3`, `FastH3`, `H3Ref`, `H3VFXEdit`, `H3Image`,
`Ideogram46`, `Veo31`, `Veo31Ref`, `KandinskySR`, `KandinskyVSR`, `FalUpscale`, `DSINENormal`,
`NormalCrafter`, `VDADepth`, `DepthPro2` or `Gemini31Pro`.

The node itself is named `Comfy_<Gizmo>` (`Fal_FalUpscale` for Fal Upscale),
numbered by Nuke. When the gizmo
part ends in a number, a `_1`, `_2` ... counter follows it
(`Comfy_NanoBanana3_1`), so Nuke doesn't count up the model's version.

### Folders and versions

Everything goes under **output root**, which defaults to
`[value root.project_directory]/Comp/Inputs/ComfyUI`. It follows the script's
project directory, or one folder up from the .nk when that is empty.

```
<output root>/
├── sources/<Name>_<Gizmo>/<Name>_<Gizmo>_Source_v001.####.exr     (rendered inputs)
│                          <Name>_<Gizmo>_Source_ref2_v001.####.exr (references)
└── outputs/<Name>_<Gizmo>/<Name>_<Gizmo>_<colorspace>_v001.####.exr
```

Fal Upscale writes PNGs under `Comp/Inputs/fal` instead, laid out the same
way, with a `.json` next to each result that records the model and settings.

With **ACES Roundtrip** off, the source names also carry `sRGB`
(`_Source_sRGB_v001`), so they don't mix with the ACES ones.

The **source** and **output** versions are separate:

- **source** + **Version up source**: Render in ComfyUI uses
  `_Source_v###` if it is already on disk, and renders it first if not. If
  only some frames are missing, only those are rendered. Changed something
  upstream? Press **Version up source** and the input is rendered fresh at the
  next render. Typing an older number goes back to that render. Both controls
  are greyed out when every connected input is a plain Read that can be sent
  as it is. A Read is rendered first when ACES Roundtrip is off (unless its
  **raw** is ticked), or when an EXR's data window doesn't match its format.
  Sources are always written full frame, black where there is no picture, so
  a small picture on a bigger canvas reaches the model with its border.
- **version** + **Version up output**: the output version, starting at 001.
  To try again from the same source (a new seed, other settings), press
  **Version up output**. The source is reused and earlier outputs are kept.
  Rendering over an existing output version asks before overwriting.
- The node's **label** shows the Name, the output version and the render
  state, e.g. `WallFix` / `v003` / `done`. The node colour follows the state:

  | State | Colour |
  |---|---|
  | `rendering`, `queued` (and `refining` for Run enhancer only) | yellow |
  | `done` | green |
  | `failed`, `cancelled` | red |
  | not rendered yet, `refined` | the normal blue |

Output frames keep the plate's frame numbers. Gizmos that make a new clip
number it from the frame that was sent; the Qwen Text to Image gizmos write
frame 1 and hold it on every frame. The colorspace tag in the file name (OCIO Write's short name, e.g. `aces2065`) sits before the version, so versions sort together.

On Windows, Nuke can't open a file path longer than 259 characters, even
though ComfyUI can write one. A deep project folder plus a long Name can
reach that, so the gizmo stops before rendering and says so: use a shorter
Name or project folder.

### Color Management

The gizmos that return a picture have a **Color Management** line in the
output section:

- **ACES Roundtrip** on: ComfyUI converts the inputs from ACES for the model
  and the result back. **output colorspace** is the colorspace of the written
  files, which the node's Read also uses, and **highlights** sets how values
  above 1 get through (see below).
- **ACES Roundtrip** off: no ACES anywhere, as when you work without it. Nuke
  writes the inputs as plain sRGB, ComfyUI passes the pixels through
  untouched, and the result is read back as sRGB. **output colorspace** and
  **highlights** do nothing then, so they are greyed out. A plain Read with
  **raw** ticked is sent as it is.

A new node sets the checkbox from Nuke's own setup: on with an ACES config or
working space, off otherwise. The status line mentions it when the two don't
match. The depth, normal, matte and text gizmos don't have the checkbox, and
neither do the LTX HDR ones, whose result has to come back through ACES.

### Highlights

Most of the models work on display-referred 0-1 images, so scene-linear
values above 1 can't go through them unchanged. Every gizmo that sends an
image to such a model has a **highlights** menu, on the Color Management line
or, where there is no **output colorspace** next to it, in the settings:

- **roll off**: the image goes in through the ACES output transform for sRGB
  and comes back through its inverse, so highlights are compressed rather
  than cut.
  They return approximately, saturated colours shift, deep shadows are
  crushed (below about 0.003 scene-linear they come back flat) and new
  near-whites come back hot (display 0.98 is about 7, 1.0 is about 16).
- **clip**: plain sRGB in and out. Values above 1 are cut, shadows stay open
  and whites stay at 1.

It defaults to **roll off** on the image and video gizmos, and to **clip** on
DSINE Normals, NormalCrafter, VDA Depth, Depth Pro 2 and LTX Alpha Gen, where it only sets
what the model sees. The LTX HDR gizmos have no menu, since they work in scene-linear,
and the Kandinsky upscalers have none either: they always clip.
On Gemini 3.1 Pro it only applies to what is sent. Fal Upscale does the
conversion in Nuke, so its **roll off** needs an ACES 1.x config there;
without one it clips.

How **roll off** is done depends on ComfyUI's OCIO config:

- **ACES 1.x** (1.2 by default): through the config's `Output - sRGB`
  colorspace.
- **ACES 1.3 / 2.0**: these configs have the output transform only as a
  display view, so the gizmo adds an **OCIO Display** node after each OCIO
  Read and an inverse one before the OCIO Write, and the status line names
  the view. The ACES 1.3 configs' `ACES 1.0 - SDR Video` view gives the same
  result as ACES 1.2. The ACES 2.0 configs only have their own
  `ACES 2.0 - SDR 100 nits (Rec.709)` view: highlights roll off a little
  more, and new near-whites come back much hotter (display 0.98 is about 20,
  1.0 about 128).

Either way, comp the result back over the plate only where it changed.

### Other controls

- **input range** / **first** / **last** (range gizmos): input range on uses
  the input's range; off uses first and last. **max frames** caps the range
  and is also passed to ComfyUI.
- **frame** + **Set to current frame** (single-frame gizmos): the frame to
  process. It doesn't follow the playhead. **hold on all frames** shows the
  result on every frame. The text to image gizmos have no frame.
- **crop** + **crop area** (LTX Alpha Gen, Qwen Image Edit, Remove
  Background, Light Blend, Outfit Swap, Nano Banana, MiniMax H3 Image,
  Ideogram 4.6 Edit, NormalCrafter, Kandinsky Image SR, Fal Upscale): send only an area of the plate, for more detail on a small fix.
  The area starts as the whole plate and follows the plate's resolution until
  you move it in the viewer. The result is put back in the full plate frame,
  except on Kandinsky Image SR and Fal Upscale, where it stays the area, upscaled.
- **seed** + **increment** (gizmos with a seed): with increment on (the
  default), the seed goes up by 1 after each render is sent, as ComfyUI's
  "increment" does, so every render is a new attempt. The seed a render used
  is in its status line. Untick increment to keep a seed and reproduce a result.
- **advanced** is a closed section on every gizmo. It holds **colorspace
  override** and the workflow's less-used settings (negative prompt, top p /
  top k, system instruction, GCP project and region). On gizmos with a prompt
  enhancer it sits right under **refine prompt** (or **enhance prompt**) and
  also holds **Run enhancer only**, **Use refined prompt** and **refined
  prompt**.
- **colorspace override**: leave it empty and the colorspace comes from the
  Read; a Read on `default` (or an OCIO role) counts as ACES2065-1. ACES 1.2,
  1.3 and 2.0 names, and nuke-default names, are matched to ComfyUI's config.
- **output colorspace**: the written files' colorspace, which the node's Read
  also uses (see [Color Management](#color-management)).
- **Reload result**, **Cancel** and **Bring in output**.
  - **Bring in output** puts a Read of the result straight under the node,
    with any extra nodes stacked below it.
  - Single-frame results come in as a still of the actual file, so they show
    on every frame.
  - LTX Alpha Gen adds a Crop and a red-to-alpha Shuffle (see below), DSINE
    Normals and NormalCrafter add their -1..1 decode, and Qwen Outpaint adds a Transform that
    lines the bigger canvas up with the plate. LTX Outpaint brings in just the
    Read. Nano Banana 3 adds a Premult (its alpha is written straight), and
    for **layers** one Read > Premult per layer, merged over each other back
    to front. The Kandinsky upscalers bring in just the Read, at the upscaled
    size.
  - The node's own Read skips Nuke's file localization, so re-rendering a
    version always shows the new files.

### Gizmo notes

- **LTX Alpha Gen**:
  - Seed, work scale and LoRA strength. **output** is `matte` (rgba = matte)
    or `input + matte alpha`. The matte is written untouched and labelled
    ACEScg.
  - With **crop** on, only the crop area is sent. **reformat** shows the
    cropped plate exactly as it's sent; the box handles are hidden while it's
    on. The input is always rendered to `sources/`, even from a plain Read.
    The matte is written at crop size and shown back in the full plate frame.
  - Each source version keeps the area it was rendered with (a `.crop.json`
    next to it). After moving the area, press **Version up source**.
  - **Bring in output** builds Read → Crop → Undo crop → Shuffle (red → rgba).
    The Undo crop puts a crop-size matte back at plate resolution and
    position, like a manual "undo crop".
- **LTX SDR to HDR (Tiled)**: seed and LoRA strength drive both stages. The
  output is at the upscaled size.
- **LTX 2.5 I2V HDR**: the input must already be real HDR; it isn't upgraded
  from SDR (use LTX SDR to HDR for that). **long edge** is the final size,
  with the input's aspect. **image strength** 1.0 locks the first frame to
  the still. The prompt is optional and describes the motion.
- **LTX Refine**: **output size** and **tile size** (how much the model sees
  at once; lower it, the output size or the frame count if it runs out of
  memory). The prompt is optional and should describe only look and style:
  named objects or people can stamp into every tile. Detail is generated, so
  faces, text and fine patterns can drift; check it against the plate.
- **LTX Layout to Render**: connect the layout clip to **layout** (it sets
  the camera and the movement) and the art-directed first frame to **first**
  (required): the layout's first frame made into the finished look with any
  image model, not the grey clay frame itself. Optional **mid** and **last**
  stills hold the look through the shot: **last** goes on the last frame
  sent, **mid** at **mid frame** (0 = the middle). Each still sends the
  layout frame at its place, or the still itself. The **prompt** describes
  the finished shot in a sentence or two; don't write "clay", "3D" or
  "Unreal". It renders at 544 px on the short side, then x2; **output size**
  scales it back to the layout's size. The mid and last frames use LTX's
  keyframe guide in both stages; Lightricks doesn't publish a ComfyUI recipe
  for them.
- **LTX Outpaint**:
  - The **extend area** box and **aspect** menu work as on Qwen Outpaint; the
    new area is generated for every frame of the range.
  - **prompt** is optional: describe the shot as a normal video prompt (the
    scene, not the edit). Empty, the model continues what it sees.
    **refine prompt** has the local Gemma enhancer rewrite it first; it doesn't
    see the plate, so leave it off with an empty prompt.
  - The plate plus extensions is fitted into a 1920x1088 working canvas
    (advanced: **max working canvas**) and scaled back to plate pixels, so the
    new area is softer than the plate (about 0.44x for a 4K plate).
  - The blend also regenerates the plate next to the new area (about 150-180 px
    at 1920 wide, see advanced: **blend dilation**) and shifts the whole frame
    slightly: Merge the original plate back over its area. No audio.
- **Qwen Image Edit / Turbo**:
  - **prompt** is the edit instruction. The plate is `<image1>`; the refs are
    `<image2>`-`<image4>`.
  - **refine prompt** lets the Qwen prompt enhancer rewrite the instruction
    first. **Run enhancer only** runs just the enhancer and shows its rewrite
    in **refined prompt**. **Use refined prompt** copies the rewrite into
    **prompt** and turns refining off.
- **Qwen Text to Image / Turbo**: no inputs. **width** and **height** set the
  size (native up to 2048x2048, multiples of 32). Same enhancer as Qwen Image
  Edit. The official pipeline uses about 40-50 steps; 25 is a faster start.
- **Qwen Outpaint**:
  - With the panel open, drag the **extend area** box outside the plate in
    the viewer. It starts as the whole plate, which adds nothing, and a side
    pulled inside the plate adds nothing either.
  - **aspect** (custom, 16:9, 9:16, 1:1) snaps the box to the smallest box of
    that shape that holds the plate, centred on it. Move the box to put more
    of the new area on one side; dragging a handle changes the shape and sets
    aspect back to custom. Anamorphic plates use the shape as seen, with the
    pixel aspect counted.
  - Keep the prompt's first sentence (the LoRA's trigger), and after `Scene:`
    describe the whole picture. The whole canvas renders within the
    **resolution** budget (1024 = about 1 MP), so big extensions lose detail
    in the plate area: comp only the new areas back in.
- **Qwen Remove Background**: say what to remove and keep in the prompt; the
  wording decides whether Qwen returns real alpha. The alpha is premultiplied
  on read.
- **Qwen Light Blend**: feed the rough comp (object already over the
  background) into `comp`, and keep `pengyu` first in the prompt (the LoRA's
  trigger). Comp the result back only around the object and its shadow.
- **Qwen Outfit Swap**: the plate is the person (image 1) and `outfit` the
  outfit picture (image 2). Add `Keep their own shoes and legwear.` to the
  prompt to keep those.
- **Flux 3 Klein Edit / Distilled**:
  - **prompt** describes the whole result with the edit folded in. The plate
    is `<ref_image_0>`, the refs are `<ref_image_1>`-`<ref_image_3>`, and box N
    is `<obj_N>`. For example: `In <ref_image_0>, replace the jacket <obj_1>
    with a navy wool overcoat; keep everything else the same.`
  - **boxes** (closed section): up to 4, each switched on, given a short
    **description** of what is in the box now (e.g. `jacket`), and dragged in
    the viewer as **area**. They start in the four corners and are sent in
    plate pixels.
  - **refine prompt** runs Flux's prompt upsampler (off by default), with the
    same enhancer buttons as Qwen. **megapixels** sets the working size (the
    result is scaled back to plate size). Steps default to 50 on base and 16 on
    distilled; base also has a **negative prompt** in advanced.
- **Nano Banana 2**:
  - **prompt** is the edit instruction. The plate is image 1; the `ref2`-`ref6`
    inputs are images 2-6.
  - **image size** (512px-4K) is the size Nano Banana renders at; the result
    is scaled back to plate size, and bigger sizes cost more. **temperature**
    controls randomness. There's no seed, so every render differs.
  - **Text to image**: connect nothing to `plate`. Pick **aspect ratio** and
    **image size**; the result stays at the model's own size. Refs still work
    and count from image 1, and crop is ignored. **aspect ratio** is greyed
    out while a plate is connected, since the plate sets the aspect.
  - **advanced** holds top p, top k, a system instruction and the **GCP
    project**. That project is billed; leave it empty to use the
    `GOOGLE_CLOUD_PROJECT` environment variable, or set your own default (see
    Local defaults).
  - The plate is padded to the nearest aspect ratio Nano Banana supports, and
    the padding is cropped off afterwards. The whole frame is regenerated.
- **Nano Banana Pro**: as Nano Banana 2, with Gemini 3 Pro Image; **image
  size** is 1K, 2K or 4K.
- **Nano Banana 3**: its own Vertex AI node, so it reaches the features
  Google's pack doesn't. **mode** picks what it does:
  - **edit / generate**: as Nano Banana 2, with refs `ref2`-`ref14` (ref7-14
    are ticked on). No plate = text to image.
  - **transparent**: draws a new isolated element with real alpha (straight;
    it is not a matte of the plate).
  - **layers**: the frame split back to front into an opaque clean background
    (gaps filled in) and transparent layers. List them in **layers**
    (`buildings, car, person`), or leave it empty for the model to pick. The
    result is one frame per layer; each layer is billed as an image.
  - **mask edit**: only the white of the `mask` arrow changes. Works at up to
    about 2K, so use crop on bigger plates.
  - **upscale**: no prompt; the frame comes back at **image size** (2K, 4K
    or 8K) and stays that big. Turn crop off.
  - **thinking** (minimal / medium / high) is how much it plans first. There
    is no temperature or seed. The files hold straight alpha; the node and
    Bring in output premultiply it.
- **Ideogram 4.6 Edit** (local, non-commercial):
  - Describe the change, not the whole picture; one change per run works
    best. The plate is image 1, `ref2`-`ref4` are images 2-4.
  - **magic prompt** (on) has Ideogram's own rewriter turn the prompt into
    its caption, with the same enhancer buttons as Qwen; off sends your text
    exactly (signs, hex colours).
  - **snapback** puts back from the full-resolution plate every pixel that
    barely changed, so only the edit differs (0 = off). Where the `mask`
    arrow is white the edit is always kept.
  - **megapixels** (2 by default) is the working size; the result is scaled
    back to plate size.
- **MiniMax H3 / FastH3 Image to Video**:
  - Connect the start frame to `first` and, optionally, an end frame to
    `last`. Prompt the motion and camera; the start frame is `<Picture 1>`.
    Pick the length in **frames**.
  - **turbo** (H3 only) runs 8 steps, much faster. FastH3 is always 8 steps.
  - **enhance prompt** has a local LLM expand a short prompt into H3's
    structured description. **remove audio from prompt description**
    (advanced, on by default) clears its sound sections; dialogue written in
    the visual description stays.
- **MiniMax H3 Reference to Video**: name references in the prompt as
  `<Video 1>`.. (motion, camera, action) and `<Picture 1>`.. (identity,
  style). Tick video 2-3 and picture 1-9 to add inputs; connected inputs are
  numbered without gaps and the status line lists the tags. It doesn't keep
  the plate. Same enhancer and remove audio option as Image to Video.
- **MiniMax H3 VFX Edit**: start the prompt with `vfx_edit:`, then one
  sentence: the edit, then what must stay the same. An optional
  `first_frame` (a frame you already fixed, named `<Picture 1>` in the
  prompt) carries that edit through the shot; use an FFP LoRA with it.
- **MiniMax H3 Image**:
  - With a plate connected it edits that frame; with none it is text to image
    at the project format's size. The plate is `<Picture 1>` and `ref2`-`ref4`
    are `<Picture 2>`-`<Picture 4>`.
  - **refine prompt** (on by default) has the official enhancer write the long
    description H3 wants from your short instruction, with the same enhancer
    buttons as Qwen. **enhancer megapixels** (advanced) is the size of the
    plate and refs it looks at.
  - **megapixels** (4-16, default 8) is the size H3 works at; the result is
    scaled back to plate size. It redraws the whole frame, so comp it back
    only where it changed.
  - If the enhancer is very slow, look for `You need pytorch with cu130 or
    higher` in ComfyUI's startup log: without it ComfyUI runs these compressed
    models on slow generic code. On an RTX 5090 the enhancer wrote about 1.4
    tokens/s on cu128 and 126 on cu130 (different image and prompt).
- **Veo 3.1 Image to Video / Reference to Video**: **model**, **duration**,
  **resolution** and **seed**; person generation and the GCP project and
  region are in advanced. Output is at Veo's own size (16:9 or 9:16), no
  audio. Reference to Video takes up to 3 pictures on `ref1`-`ref3` (ref1 can
  be the plate) and doesn't start on the frame. Weapon or violence wording
  gets blocked by Google's filter.
- **Fal Upscale** (Nodes > FalGizmos): runs on [fal.ai](https://fal.ai)
  straight from Nuke, one frame at a time.
  - **model** picks the upscaler, and its own settings show up below it. Topaz
    Precision and Bria Upscale Exact stay faithful to the picture, Topaz
    Generative rebuilds detail, Crystal is made for faces and Recraft Crisp
    for graphics and AI images. **scale** goes up to 4x or 8x depending on the
    model; Recraft Crisp has a fixed one. **cost** shows the model's price when
    the gizmo was made: check fal's site for the current one.
  - Every render is a paid call on your own fal account. Create a key on fal's
    site, put it in an environment variable named `FAL_KEY` for your user, and
    restart Nuke. The gizmo only reads it from there: it has no field for it,
    and never writes it to the script or the output files. Don't put the key
    in a script, in `menu.py` or in a repo.
  - With **crop** on, only that area is sent, and the result is that area,
    upscaled: it isn't put back into the plate frame.
  - The frame is sent as an 8-bit sRGB PNG and uploaded to fal's storage: mind
    client confidentiality.
  - **timeout** (advanced, 15 minutes) cancels a request that takes too long.
- **DSINE Normals**: fov, iterations and resolution. **output** is
  `normals -1..1` or `encoded 0..1`.
- **NormalCrafter**: **resolution** is the longest side the model sees (1024;
  the result is scaled back to plate size), **window** how many frames it
  processes together and **step** how far that window moves. For flicker,
  raise **window** or keep **step** below it. Out of memory: lower
  **resolution**, then **window**, then **decode chunk** (advanced). Same
  **output** menu as DSINE; its axis directions haven't been compared with
  DSINE's, so check before mixing them. Desqueeze anamorphic plates first.
- **VDA Depth**: relative inverse depth (white = near, black = far), not
  metric. 0-1 is normalised over the frames sent, so render the whole shot in
  one go. **input size** is the short side the model sees: higher means more
  detail and much more VRAM. Desqueeze anamorphic plates first.
- **Kandinsky Image SR**: **scale** x1 (clean up at the same size), x2 or
  x4, and **creativity** 0-8 (4 = the model's default): higher invents more
  detail, lower keeps text, faces and fine patterns truer. One frame only,
  as each frame is upscaled on its own and a range would flicker. The first
  render downloads the model (8 GB). x4 of a 4K plate is a 16K image.
- **Kandinsky Video SR**: **scale** 2x or 4x; **tile overlap** and **seed**
  are in advanced. Up to 361 frames (15 s at 24 fps) per render: split longer
  shots. The frame count is padded to what the model takes and trimmed back,
  and frames are never dropped, so other frame rates than 24 work but are a
  little off its training. The model works in 8 bits and holds the whole
  upscaled shot in RAM: HD x4 or 4K plates need short ranges.

  **Known problem (2026-12):** the node pack as published (0.1.4) can run out
  of graphics memory while decoding and take ComfyUI down with it. On an RTX
  5090 (32 GB, Windows) HD x2 crashed, and a shorter range didn't help. The
  fix isn't in the pack yet: see
  [kandinsky-video-sr#12](https://github.com/kandinskylab/kandinsky-video-sr/pull/12).
  With a similar fix, 193 HD frames x2 took 45 minutes on that card.
- **Depth Pro 2**: metric depth in metres from the camera along its axis
  (z-depth), consistent over the shot. With **focal length** 0 the model
  estimates it, one value for the shot; give the lens (mm) and **film back
  width** (mm, as a Camera's horizontal aperture) to get the scale right. Far
  areas and sky are clamped to **max depth**. **model** picks H+ (the best,
  downloaded by the installer) or the lighter L / B / S. It runs at full plate
  size: out of memory, lower **window** or **scale** (advanced). Desqueeze
  anamorphic plates first.
- **Gemini 3.1 Pro** (text, not images):
  - **send**: `frame` (one frame, as PNG), `frame range as video` (the range as
    an H.264 MP4, up to 600 frames) or `text only` (just the prompt).
  - **model** (3.1 Pro, 3 Flash, 3.1 Flash Lite), **temperature** and **max
    output tokens**; top p, top k, system instruction and GCP project are in
    advanced.
  - The answer appears in **reply** and is saved as
    `outputs/<Name>_Gemini31Pro/<Name>_Gemini31Pro_v###.txt`. **Copy reply**
    puts it on the clipboard; **Send to prompt below** writes it into the
    prompt of every ComfyGizmo connected below this node.

### Local defaults

Machine- or account-specific defaults live in `~/.nuke/comfygizmos_prefs.json`
rather than in the repo:

```json
{
  "host": "http://127.0.0.1:8188",
  "output_subpath": "Comp/Inputs/ComfyUI",
  "knob_defaults": {
    "nano_banana2": {"gcp_project": "your-gcp-project"},
    "nano_banana_pro": {"gcp_project": "your-gcp-project"},
    "nano_banana3": {"gcp_project": "your-gcp-project"},
    "veo31_i2v": {"gcp_project": "your-gcp-project"},
    "veo31_r2v": {"gcp_project": "your-gcp-project"},
    "gemini31_pro": {"gcp_project": "your-gcp-project"}
  }
}
```

`knob_defaults` sets the starting value of any knob, per workflow id, on newly
created nodes.

The installer adds three more keys; without them every gizmo is shown and the
Full models are used:

- `"tier"`: `"full"` or `"medium"`, the model size. The gizmos point their
  model loaders at that size's files when they render.
- `"fp4"`: `false` swaps NVFP4 models for their int8 versions (cards older
  than RTX 50).
- `"gizmos"`: the workflow ids shown in **Nodes > ComfyUI**.
- `"known"`: every workflow there was when the installer ran. Gizmos added
  in a later update are shown, and ticked and marked new in the installer,
  until you untick them.

## Comfy Gizmos Addon (Blender)

The same workflows, driven from a Blender camera. It shares the ComfyUI
client, workflows, model size and settings file with the gizmos, so set up
ComfyUI with the installer above first.

| Workflow | What it does | Sends |
|---|---|---|
| **Nano Banana Pro** | Turns the camera view into a photograph, or edits it from your prompt. Starts with a "turn this 3D render into a real photograph" prompt | the current frame |
| **Nano Banana 3** | The same, plus **transparent** and **upscale** modes (layers and mask edit are Nuke only) | the current frame |
| **MiniMax H3 Image** | The same, locally | the current frame |
| **Ideogram 4.6 Edit** | The same, locally (non-commercial). Snapback starts at 0 here, since a render-to-photo pass changes the whole frame | the current frame |
| **LTX Layout to Render** | Turns a playblast of the camera into a finished shot, with the look from a first still and optional mid and last stills | the frame range, up to 241 |
| **Comfy Tatami Material** | Turns a texture image or a text prompt into five PBR maps and a Blender material (see [below](#comfy-tatami-material)) | an image file or a prompt, not the camera view |

**Install:** run `python blender/install_blender.py`. It copies the add-on
into the newest Blender's `scripts/addons`; pass another `scripts/addons`
folder to install it elsewhere. Then enable **Comfy Gizmos Addon** in
**Preferences > Add-ons**. Run it again to update. Workflows unticked in the
installer don't get a panel.

**Preferences:** the ComfyUI address, the output folder (default `//comfy`,
next to the `.blend`) and the GCP project for Nano Banana Pro and 3 (empty = the
gizmos' `knob_defaults` in `~/.nuke/comfygizmos_prefs.json`, then
`GOOGLE_CLOUD_PROJECT`).

**Use:** **3D Viewport > Sidebar > ComfyGizmos**, with a camera active. Each
workflow has its own panel; settings are kept per camera (Comfy Tatami's on
the scene).

- **plate / layout:** **Cycles** renders the frame with your render settings
  (compositor off), whatever the viewport shows. **Solid** is a quick
  Solid-shaded viewport grab through the camera, overlays off. LTX Layout
  defaults to Solid, a playblast of the range; Cycles there renders every
  frame and Blender waits.
- **prompt:** shown in the panel; **Edit** opens it in the Text Editor, and
  the panel follows as you type.
- **References / Stills:** an image file, or a take of the same camera from
  the button next to it, e.g. a Nano Banana Pro take as LTX Layout's
  **first** still. On the still-image workflows, **Style ref** next to a
  reference adds "use image N as style reference" to the prompt, and **Send
  to LTX Layout to Render** makes the shown take that workflow's first still.
- **Refined prompt:** on workflows with a prompt enhancer, its rewrite is
  shown in a box you can collapse.
- All of them work like the gizmos' versions: the plate is a **source**
  version (`<workflow>/sources/`, reused while that frame is on disk, so
  trying again doesn't render Blender again) and each render an **output**
  version (`<workflow>/outputs/v###/`, with `take.json`), each with Version
  up. After changing the scene, press **Version up source**, or the old plate
  is sent again. The shown output is the camera's background image (a sequence
  for LTX Layout).
- LTX Layout's source is a playblast of the whole range. If you make the range
  longer, only the missing frames are made; frames of another size or mode
  (Solid / Cycles) are refused, so a clip never mixes them. **Make playblast**
  makes the source without sending it, and **Play** shows it in the animation
  player set in Blender's preferences. Takes from before it had versions still
  show, and output numbers go on after them.
- **Add to compositor** adds the shown output as an Image node. On LTX Layout,
  **Use output v###'s settings** loads the prompt, seed, stills, range and
  source version it was made with.

Everything is plain sRGB in and out: the plate is saved through the Standard
view, and results come back as sRGB PNGs (16-bit for LTX Layout). In a file
whose working space is ACEScg, the camera background uses a copy of the
result tagged *sRGB Encoded AP1*, to work around Blender drawing background
images too dark there; the compositor uses the plain image.

### Comfy Tatami Material

Makes five maps (base colour, normal, height, roughness and AO) and builds a
material from them. It doesn't render the scene or use the camera.

- **Image**: an image file, or the Base Color image of the active object's
  material. A flat, evenly lit photo of a surface from straight above works
  best, square and 1-2K. Anything longer than **max size** (2048) is scaled
  down first.
- **Text**: MiniMax H3 Image makes a seamless texture from the **prompt**
  first, at **texture size** 1024 or 2048. Start like the default prompt,
  "Seamless tileable texture, flat top-down orthographic view of ...". With
  **increment** on, the seed goes up by 1 after each render.
- **seamless** keeps the maps tileable. Turn it off for an image that doesn't
  tile, so its opposite edges don't blend.
- **Make material** renders the maps, builds the material `<Name>_Tatami` and,
  with **Assign to selected** on, puts it on the selected objects. **Tiling**
  sets how often it repeats across the UVs, and **Bump strength** how strong
  the height map is (bump only, the mesh isn't displaced). **AO into base
  colour** multiplies the AO in, and **Flip normal green** inverts the
  normal map's green channel, if the relief looks inside out.
- Each render is a new take in
  `<output folder>/<blend>/Materials/<Name>_Tatami/v###/`, with the maps as
  PNGs and `take.json`. **Apply take** rebuilds the material from the take you
  pick, with the current material settings. The material's nodes are replaced
  each time, so rename the material first if you edited it by hand.

## Adding a workflow

1. Build it in ComfyUI with an **OCIO Read** in and an **OCIO Write** out.
   Subgraphs are fine; the API export flattens them. If the model's VAE
   returns RGBA, split off the alpha (or go through Plate Restore) before the
   OCIO Write, which misorders a 4-channel image.
2. Export it in API format: *Save (API)*, or `app.graphToPrompt()` in the
   browser console. Clear the OCIO Write's folder and filename first.
3. Run
   `python tools/make_api.py export.json comfygizmos/workflows/<id>.api.json <write_node_id> [ids of preview-only nodes to drop]`
4. Write `comfygizmos/workflows/<id>.json`, using an existing manifest as the
   template. It holds:
   - the read and write node ids
   - `suffix`, which becomes the gizmo name
   - `frames: single` or a range with `max_frames`
   - optional `"blender_only": true` for a workflow that only the Blender
     add-on uses, as Comfy Tatami: it gets no Nuke node
   - the output kind (`matte` / `image` / `normals`) and colorspace, plus
     `"no_colour_management": true` for an `image` whose result must come back
     through ACES (no ACES Roundtrip checkbox), as on the LTX HDR gizmos
   - `usage`: the lines of the **How to use** tab
   - optional `refs` and `enhancer`
   - the knobs to expose: each one is a `node` + `input` in the API graph, or
     a list of `targets` when one knob drives several nodes. Types are `int`,
     `float`, `bool`, `string`, `multiline`, `choice` (with `values`, and
     optional `labels` for what the menu shows) and `bbox` (a box in the
     viewer). Two types only lay out the panel: `divider` (a heading) and
     `group` (a closed section up to the next group). `env_fallback` names an
     environment variable that is used when the knob is left empty. On a
     `bool`, `invert` flips the value sent, for switches that mean the
     opposite. `near_refined` places an advanced knob right under the
     **refined prompt** box.
   - optional `boxes` ({`node`, `count`, `after`}): area boxes for a Create
     Bounding Boxes node, as on the Flux gizmos.
   - optional `crop` ({`default`, optional `uncrop`}): the source crop, as on
     LTX Alpha Gen. `"uncrop": false` keeps the result as the cropped area
     instead of putting it back in the plate frame, for upscalers.
   - optional `extend_area` ({`node`, optional `prefix`}): pads the plate out
     to a `bbox` knob named `extend_area`, as on Qwen Outpaint. The box is sent
     as the node's `left` / `right` / `top` / `bottom` inputs, with `prefix`
     in front (`extend_` on LTX Outpaint).
   - optional `no_input` (the gizmo has no input), or `no_plate`
     ({`remove`, `unlink`, `relink`, `set`, `write_images`, `write_alpha`}):
     the graph changes that turn it into text to image when no plate is
     connected, as on Nano Banana.
   - optional `mask_input` ({`name`, `unlink_when_off`}): a matte arrow at
     input 1 whose alpha is sent with the plate, as on Nano Banana 3.
   - optional `open_count` ({`knob`, `values`}): for those knob values the
     result has as many frames as the OCIO Write reports (`count`), as Nano
     Banana 3's layers.
   - a knob `target` can carry a `map` ({knob value: value sent}) when one
     node needs other values than the rest.
   - optional `default_name`: the Name a new node starts with.
   - in `refs`, a ref can be `required` (`true`, or a sentence saying what
     to connect), sit at a `position` in the clip (`{"at": "last"}` or
     `{"knob": name}`, with `targets` for the frame index), and `bypass` its
     guide nodes when nothing is connected (`[{node, outputs}]`), as on LTX
     Layout to Render.
5. If the graph loads a model file that isn't in the catalog yet, add it to
   `SOURCES` in `tools/make_catalog.py` (and its smaller version to `MEDIUM`,
   if there is one), then run `python tools/make_catalog.py`. It reads sizes
   from Hugging Face and stops if any workflow loads a file it doesn't know.
   A file can sit in a sub-folder (`bundle/vae/x.safetensors`, written with
   `/`; the gizmos send the ComfyUI machine's own separator), and a 4th item
   lists files the installer fetches with it (config files, or
   `(name, repo, path)` from another repo). A new custom node goes in
   `PACKS` (with `subdir` when the pack is one folder of its repo,
   `requirements: false` to skip a requirements.txt that doesn't install from
   there, and `pip` for packages to install), a ComfyUI node newer than
   `MIN_COMFYUI` in `NODE_VERSIONS`, and the gizmo in a `FAMILIES` group.
6. Run `python install.py` (or the installer) and restart Nuke.

## Tests

These need ComfyUI running and do real renders. Run each with
`Nuke14.1.exe --nukex -i -t tests/<test>.py <repo_dir> <project_dir> ...`
(see each file's docstring). Prefix frame numbers with `f`, as in `f1001`,
because Nuke reads bare numbers as a frame range.

- `nuke_test_naming.py`: Name, sources/outputs, and the source and output
  versions.
- `nuke_test.py`, `nuke_test_workflow.py`, `nuke_test_qwen.py`,
  `nuke_test_normals.py`: end-to-end per gizmo. The gizmos added since
  (text to image, Outpaint, the video gizmos, MiniMax H3 Image, NormalCrafter,
  VDA Depth, LTX Refine, LTX Layout to Render, LTX Outpaint, I2V HDR,
  Ideogram 4.6 Edit, the Kandinsky upscalers and Depth Pro 2) have no tests yet, and the Google and fal gizmos have
  none because every run is a paid API call.
- `test_colorspace.py`: colorspace name matching against the live ComfyUI.
