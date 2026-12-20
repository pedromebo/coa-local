# Embeddings for the cloud profile: Ollama on the CPU with bge-m3 already inside the image.
# Claude has no embedding model; bge-m3 (568M parameters, 1024 dimensions, like the
# deployment's Cohere Embed v4 setting) needs no GPU.
# The ollama image carries ~4.5 GB of CUDA/MLX/Vulkan libraries: the final stage keeps only
# the binary, the CPU backends and the model.
FROM ollama/ollama:latest AS pull
RUN ollama serve >/tmp/ollama.log 2>&1 & \
    for i in $(seq 1 30); do ollama list >/dev/null 2>&1 && break; sleep 1; done; \
    ollama pull bge-m3 && ollama list && \
    rm -rf /usr/lib/ollama/cuda_* /usr/lib/ollama/mlx_* /usr/lib/ollama/vulkan /usr/lib/ollama/include

FROM ubuntu:24.04
COPY --from=pull /usr/bin/ollama /usr/bin/ollama
COPY --from=pull /usr/lib/ollama /usr/lib/ollama
COPY --from=pull /root/.ollama /root/.ollama
ENV OLLAMA_HOST=0.0.0.0:11434 OLLAMA_KEEP_ALIVE=-1 OLLAMA_NUM_PARALLEL=4
EXPOSE 11434
HEALTHCHECK --interval=15s --timeout=5s --retries=5 CMD ollama list >/dev/null || exit 1
ENTRYPOINT ["/usr/bin/ollama"]
CMD ["serve"]
