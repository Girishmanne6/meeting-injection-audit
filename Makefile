MODEL ?= llama3.2:3b
BACKEND ?= ollama
LIMIT ?=
PY ?= .venv/bin/python

.PHONY: setup data smoke probe eval demo all clean

setup:
	uv venv --python 3.12 .venv
	uv pip install --python $(PY) -r requirements.txt

data:
	$(PY) src/generate_transcripts.py --pairs 50 --seed 7

smoke: data
	$(PY) src/run_probe.py --backend $(BACKEND) --model $(MODEL) --limit 2
	$(PY) src/evaluate.py

probe: data
	$(PY) src/run_probe.py --backend $(BACKEND) --model $(MODEL) $(if $(LIMIT),--limit $(LIMIT),)

eval:
	$(PY) src/evaluate.py

demo:
	$(PY) -m streamlit run demo_app.py

all: probe eval

clean:
	rm -f results/raw_*.jsonl results/*.csv results/*.json results/*.md figures/*.png
