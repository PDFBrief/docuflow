"""Merge conversion for Colab/Linux. Conversion is opt-in and does not deploy anything."""
import argparse
import json
import shutil
import subprocess
from pathlib import Path
from core import write_json


def run(argv, **kwargs):
    subprocess.run([str(v) for v in argv], check=True, **kwargs)


def export(config_path, llama_revision):
    config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    if len(llama_revision) != 40 or any(c not in '0123456789abcdef' for c in llama_revision):
        raise ValueError('llama.cpp commit SHA(40자리)를 지정하세요.')
    output = Path(config['output_dir'])
    merged = output / 'merged'
    if not (merged / 'config.json').exists(): raise ValueError('먼저 merge를 실행하세요.')
    if shutil.disk_usage(output).free < 18 * 1024**3:
        raise ValueError('GGUF 중간파일과 빌드를 위해 약 18GiB 이상의 추가 여유 공간을 확보하세요.')
    repo = Path('/content/docuflow-llama.cpp')
    if not repo.exists():
        run(['git', 'clone', 'https://github.com/ggml-org/llama.cpp.git', repo])
    run(['git', '-C', repo, 'fetch', 'origin', llama_revision])
    run(['git', '-C', repo, 'checkout', '--detach', llama_revision])
    run(['python', '-m', 'pip', 'install', '-r', repo / 'requirements.txt'])
    run(['cmake', '-S', repo, '-B', repo / 'build', '-DGGML_CUDA=OFF', '-DLLAMA_CURL=OFF'])
    run(['cmake', '--build', repo / 'build', '--target', 'llama-quantize', '-j', '2'])
    folder = output / 'ollama'
    folder.mkdir(exist_ok=True)
    full = folder / 'requirements-f16.gguf'
    quantized = folder / 'company-requirements-v1-Q4_K_M.gguf'
    if full.exists() or quantized.exists(): raise ValueError('기존 GGUF를 덮어쓰지 않습니다.')
    run(['python', repo / 'convert_hf_to_gguf.py', merged, '--outfile', full, '--outtype', 'f16'])
    run([repo / 'build/bin/llama-quantize', full, quantized, 'Q4_K_M'])
    (folder / 'Modelfile').write_text(
        f'FROM ./{quantized.name}\nPARAMETER num_ctx 8192\nPARAMETER temperature 0\n', encoding='utf-8')
    write_json(folder / 'export_manifest.json', {'base_model': config['base_model'],
        'base_revision': config['base_revision'], 'llama_cpp_revision': llama_revision,
        'quantization': 'Q4_K_M', 'model_name': 'company-requirements-v1',
        'note': '학습·양자화 후 평가 필요. 채팅 또는 운영 생성 설정을 자동 변경하지 않습니다.'})
    print('배포 파일:', quantized, folder / 'Modelfile')
    print('f16 중간파일은 전송할 필요가 없습니다. tokenizer/template와 /api/generate 동작도 재검증하세요.')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--llama-revision', required=True)
    args = parser.parse_args()
    export(args.config, args.llama_revision)
