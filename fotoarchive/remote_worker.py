"""Disposable Linux GPU owner. Unpacked photographs only exist in RAM."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from PIL import Image, ImageOps
from .config import Settings, LLAMA_RELEASE
from .inference import VisionLanguage, Embedder, GPUUnavailable
from .faces import FaceModels
from .remote_protocol import unpack
from .remote_exec import die_with_parent


def record_stage_error(output, stage, exc):
    output['stages'].pop(stage, None)
    output['errors'][stage] = str(exc)[:500]
    # Invalid/truncated model output is specific to this input, not evidence
    # of a broken CUDA process. Infrastructure errors still recycle the owner.
    if not isinstance(exc, ValueError):
        output['restart_worker'] = True


class CudaVision(VisionLanguage):
    def _start(self):
        if self.process and self.process.poll() is None:
            return
        self.close()
        executables = list((self.cfg.data_dir/'runtime'/LLAMA_RELEASE).rglob('llama-server'))
        if not executables:
            raise GPUUnavailable('CUDA llama-server is not installed')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        self.base_url = f'http://127.0.0.1:{port}'
        folder = self.cfg.data_dir/'models/qwen'
        self.log_path = self.cfg.data_dir/'logs/llama-cuda.log'
        self.log_handle = self.log_path.open('w')
        self.process = subprocess.Popen([sys.executable,'-m','fotoarchive.remote_exec',str(executables[0]),'-m',str(folder/'Qwen3VL-4B-Instruct-Q4_K_M.gguf'),
            '--mmproj',str(folder/'mmproj-Qwen3VL-4B-Instruct-F16.gguf'),'--host','127.0.0.1','--port',str(port),
            '--api-key',self.token,'-ngl','99','-c','8192','--parallel','1','--threads','6','--flash-attn','on',
            '--jinja','-lv','4'],stdout=self.log_handle,stderr=subprocess.STDOUT)
        deadline = time.monotonic()+180
        while time.monotonic()<deadline:
            if self.process.poll() is not None:
                raise GPUUnavailable('CUDA vision process stopped')
            try:
                if self.session.get(self.base_url+'/health',timeout=1).ok:
                    log = self.log_path.read_text(errors='replace')
                    layers = re.search(r'offloaded (\d+)/(\d+) layers to GPU',log)
                    if not layers or int(layers[1])==0 or layers[1]!=layers[2] or not re.search(r'CLIP using CUDA',log):
                        self.close()
                        raise GPUUnavailable('CUDA offload of vision and language models was not confirmed')
                    return
            except __import__('requests').RequestException:
                pass
            time.sleep(.25)
        self.close()
        raise TimeoutError('CUDA model startup timed out')


def photo_caption(vision, image_data, attempt):
    if not attempt:
        value = vision.describe(image_data=image_data)
    else:
        # A deterministic model can repeat the same truncation indefinitely.
        # Reduce requested detail on each retry and allow room for closing JSON.
        schema = dict(type='object',properties=dict(description=dict(type='string')))
        for field in ('objects','actions','uncertainties'):
            schema['properties'][field] = dict(type='array',items=dict(type='string'))
        schema.update(required=list(schema['properties']),additionalProperties=False)
        limit = (6,3,1)[min(3,attempt)-1]
        prompt = (f'Кратко опиши фото на русском языке. В description одно предложение до {limit*5} слов. '
                  f'В каждом списке до {limit} коротких фраз. objects — видимые предметы, actions — действия, '
                  'uncertainties — сомнения. Если данных нет, верни пустой список. '
                  'Не угадывай имена, место и время. Не повторяй текст.')
        value = vision.complete(prompt,schema,max_tokens=1024,image_data=image_data)
    if (not isinstance(value,dict) or not isinstance(value.get('description'),str)
            or not value['description'].strip() or any(not isinstance(value.get(k),list)
            or any(not isinstance(x,str) for x in value[k]) for k in ('objects','actions','uncertainties'))):
        raise ValueError('Некорректное описание фотографии')
    return value


def prepare_photo_input(job, embedder):
    raw = unpack(Path(job['blob']).read_bytes())
    with Image.open(io.BytesIO(raw)) as source:
        source.load()
        return embedder.prepare_pil(ImageOps.exif_transpose(source).convert('RGB'))


def embedding_batch(jobs, pool, get_model, proof):
    started = time.monotonic()
    results = [dict(id=j['id'], stages={}, errors={}, providers={}) for j in jobs]
    ready, pixels = [], []
    try:
        embedder = get_model()
        inputs = [pool.submit(prepare_photo_input, job, embedder) for job in jobs]
        for result, future in zip(results, inputs):
            try:
                pixels.append(future.result())
                ready.append(result)
            except Exception as exc:
                result['errors']['embedding'] = str(exc)[:500]
        if ready:
            vectors = embedder.prepared_images(pixels)
            if len(vectors) != len(ready):
                raise GPUUnavailable('Incomplete CUDA embedding batch')
            session = embedder._session('vision')
            evidence = proof('siglip', session)
            for result, vector in zip(ready, vectors):
                result['stages']['embedding'] = vector.tolist()
                result['providers']['embedding'] = session.get_providers()[0]
                if evidence:
                    result['gpu_proof'] = {'siglip': evidence}
    except Exception as exc:
        for result in results:
            if not result['errors']:
                record_stage_error(result, 'embedding', exc)
    elapsed = (time.monotonic()-started)/len(results)
    for result in results:
        result['elapsed'] = elapsed
    return dict(id=results[0]['id'],batch=results)


def main():
    die_with_parent()
    import onnxruntime as ort
    ort.preload_dlls(directory='')
    cfg = Settings(data_dir=Path(os.environ['FOTOARCHIVE_REMOTE_DATA']))
    cfg.initialize()
    embedder = faces = vision = None
    from .video_runtime import VideoOwner
    video_owner = VideoOwner(cfg, cuda=True)
    profiled = set()
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='search-input')

    def get_model():
        nonlocal embedder
        embedder = embedder or Embedder(cfg,profile=True,provider='CUDAExecutionProvider')
        return embedder

    def proof(name,session):
        if name in profiled:
            return None
        path=session.end_profiling()
        events=json.loads(Path(path).read_text())
        counts={}
        for event in events:
            provider=event.get('args',{}).get('provider')
            if provider:
                counts[provider]=counts.get(provider,0)+1
        math_nodes = sum(1 for event in events if event.get('args',{}).get('provider')=='CUDAExecutionProvider'
                         and event['args'].get('op_name','').startswith(('Conv','FusedConv','MatMul','FusedMatMul','Gemm','Attention')))
        if not counts.get('CUDAExecutionProvider') or not math_nodes:
            raise GPUUnavailable(f'{name}: CUDA kernel execution was not confirmed')
        counts['CUDA_math_nodes'] = math_nodes
        profiled.add(name)
        return counts
    for line in sys.stdin:
        job = json.loads(line)
        if 'batch' in job:
            video_owner.close()
            output = embedding_batch(job['batch'], pool, get_model, proof)
            print('RESULT\t'+json.dumps(output),flush=True)
            continue
        started = time.monotonic()
        output = dict(id=job['id'],stages={},errors={},providers={})
        try:
            raw = unpack(Path(job['blob']).read_bytes())
            if 'video' in job['stages']:
                from .video_content import VideoInput
                data = VideoInput.decode(raw)
                image = None
            else:
                with Image.open(io.BytesIO(raw)) as source:
                    source.load()
                    image = ImageOps.exif_transpose(source).convert('RGB')
            del raw
            for stage in job['stages']:
                try:
                    if stage=='video':
                        from .video_worker import analyze
                        from .config import VIDEO_INTERN_REV, VIDEO_OMNI_REV, QWEN_REV
                        model_name = job['context']['model']
                        if vision and model_name=='omni':
                            vision.close(); vision = None
                        embedder = embedder or Embedder(cfg,profile=True,provider='CUDAExecutionProvider')
                        faces = faces or FaceModels(cfg,profile=True,provider='CUDAExecutionProvider')
                        evidence = {}
                        def describe_video(data, labelled, bindings, batches):
                            value = video_owner.run(dict(blob=job['blob'], model=model_name,
                                attempt=job['context'].get('attempt',0),
                                people=job['context'].get('people', []),
                                faces=[[dict(box=f['box'], vector=f['vector'].tolist()) for f in batch] for batch in batches]))
                            evidence.update(value.get('gpu_proof', {}))
                            return value['caption']
                        value = analyze(data, embedder, faces, describe_video, job['context'].get('people', []))
                        from .video_caption import structure_narrative,needs_translation,caption_vector
                        if 'narrative' in value['caption'] or needs_translation(value['caption']):
                            vision = vision or CudaVision(cfg)
                            source = value['caption'].get('narrative') or json.dumps(value['caption'],ensure_ascii=False)
                            value['caption'] = structure_narrative(vision,source,data.metadata,data.has_audio and model_name=='omni')
                        value['text_vector']=caption_vector(embedder,value['caption']).tolist()
                        value.update(model=('MiniCPM-o 4.5:'+VIDEO_OMNI_REV if model_name=='omni' else 'InternVideo2.5:'+VIDEO_INTERN_REV),
                                     backend='CUDA BF16', formatter_model='Qwen3-VL-4B Q4_K_M:'+QWEN_REV,
                                     audio_used=data.has_audio and model_name=='omni', gpu_proof=evidence)
                        output['stages'][stage] = value
                        output['providers'][stage] = 'CUDA (video + audio + SigLIP + faces)' if model_name=='omni' else 'CUDA (video + SigLIP + faces)'
                        for name,session in [('siglip',embedder._session('vision')),('siglip-text',embedder._session('text')),*faces.sessions.items()]:
                            if name!='sface' or any(frame['faces'] for frame in value['frames']):
                                verified = proof(name,session)
                                if verified:
                                    output.setdefault('gpu_proof',{})[name]=verified
                                    value['gpu_proof'][name]=verified
                        del data
                    elif stage=='embedding':
                        embedder = embedder or Embedder(cfg,profile=True,provider='CUDAExecutionProvider')
                        output['stages'][stage] = embedder.prepared_images([embedder.prepare_pil(image)])[0].tolist()
                        output['providers'][stage] = embedder._session('vision').get_providers()[0]
                        evidence=proof('siglip',embedder._session('vision'))
                        if evidence:
                            output.setdefault('gpu_proof',{})['siglip']=evidence
                    elif stage=='faces':
                        faces = faces or FaceModels(cfg,profile=True,provider='CUDAExecutionProvider')
                        records = faces.process_pil(image)
                        for record in records:
                            stream = io.BytesIO()
                            record['portrait'].save(stream,format='PNG')
                            record['portrait'] = base64.b64encode(stream.getvalue()).decode()
                            record['vector'] = record['vector'].tolist()
                        output['stages'][stage] = records
                        output['providers'][stage] = {k:v.get_providers()[0] for k,v in faces.sessions.items()}
                        for name,session in faces.sessions.items():
                            if name=='yunet' or records:
                                evidence=proof(name,session)
                                if evidence:
                                    output.setdefault('gpu_proof',{})[name]=evidence
                    elif stage=='caption':
                        video_owner.close()
                        vision = vision or CudaVision(cfg)
                        preview = image.copy()
                        preview.thumbnail((1008,1008),Image.Resampling.LANCZOS)
                        stream = io.BytesIO()
                        preview.save(stream,format='JPEG',quality=90)
                        output['stages'][stage] = photo_caption(vision,stream.getvalue(),job['context'].get('attempt',0))
                        output['providers'][stage] = 'CUDA (all layers + vision projector)'
                    elif stage=='location':
                        location = job['context']['location']
                        text = location['geo_text']
                        geo_vector = None
                        if text:
                            embedder = embedder or Embedder(cfg,profile=True,provider='CUDAExecutionProvider')
                            geo_vector = embedder.text(text).tolist()
                            evidence = proof('siglip-text',embedder._session('text'))
                            if evidence:
                                output.setdefault('gpu_proof',{})['siglip-text']=evidence
                        output['stages'][stage] = dict(location=location,vector=geo_vector)
                        output['providers'][stage] = 'CUDAExecutionProvider' if text else 'metadata'
                except Exception as exc:
                    record_stage_error(output,stage,exc)
        except Exception as exc:
            output['errors'] = {stage:str(exc)[:500] for stage in job['stages']}
        output['elapsed'] = time.monotonic()-started
        print('RESULT\t'+json.dumps(output,ensure_ascii=False),flush=True)
        if vision and vision.log_handle and vision.log_path.stat().st_size>8*1024**2:
            vision.log_handle.seek(0)
            vision.log_handle.truncate()


if __name__=='__main__':
    main()
