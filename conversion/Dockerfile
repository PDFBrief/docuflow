FROM ubuntu:22.04

RUN apt-get update && apt-get install -y \
    libreoffice \
    python3 \
    python3-pip \
    curl \
    ca-certificates \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/
RUN pip3 install -r requirements.txt

# Install agent-hwp for HWP/HWPX->PDF rendering.
RUN curl -fsSL https://raw.githubusercontent.com/STAIxBWLB/agent-hwp/main/scripts/install.sh | sh -s -- --dir /usr/local/bin

COPY app /app/app

EXPOSE 8001

CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
