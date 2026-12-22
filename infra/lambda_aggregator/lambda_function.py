import json
import os
import urllib.parse
import boto3
import tenseal as ts
import botocore

s3_client = boto3.client('s3')
TOTAL_HOSPITALS = int(os.environ.get('TOTAL_HOSPITALS', '3'))

# Cache em memória para reutilizar o contexto público em invocações quentes (Warm Starts)
_cached_contexts = {}


def _get_public_context(bucket: str, context_key: str = 'keys/public_context.bytes'):
    cache_key = (bucket, context_key)
    if cache_key in _cached_contexts:
        return _cached_contexts[cache_key]

    local_context_path = '/tmp/public_context.bytes'
    if not os.path.exists(local_context_path):
        s3_client.download_file(bucket, context_key, local_context_path)

    with open(local_context_path, 'rb') as f:
        public_context = ts.context_from(f.read())

    _cached_contexts[cache_key] = public_context
    return public_context


def _list_chunk_files(bucket: str, prefix: str, chunk_file: str):
    """Lista todos os ficheiros de um chunk com paginação (evita truncagem aos 1000 objetos)."""
    paginator = s3_client.get_paginator('list_objects_v2')
    ficheiros = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get('Contents', []):
            if obj['Key'].endswith(chunk_file):
                ficheiros.append(obj['Key'])
    return ficheiros


def _try_acquire_lock(bucket: str, lock_key: str) -> bool:
    """Adquire um lock atómico no S3 usando escrita condicional (IfNoneMatch='*')."""
    try:
        s3_client.put_object(
            Bucket=bucket,
            Key=lock_key,
            Body=b'locked',
            IfNoneMatch='*',
        )
        return True
    except botocore.exceptions.ClientError as e:
        error_code = e.response.get('Error', {}).get('Code', '')
        if error_code in ('PreconditionFailed', '412'):
            return False
        raise


def lambda_handler(event, context):
    # O S3 pode agrupar vários eventos (uploads simultâneos) numa só chamada à Lambda.
    for record in event.get('Records', []):
        bucket = record['s3']['bucket']['name']
        key = urllib.parse.unquote_plus(record['s3']['object']['key'], encoding='utf-8')

        parts = key.split('/')
        if len(parts) != 4 or parts[0] != 'incoming':
            print(f"Ficheiro {key} ignorado (fora da pasta incoming).")
            continue

        ronda = parts[1]
        chunk_file = parts[3]  # Ex: "chunk_0.bytes"
        chunk_name = chunk_file.removesuffix('.bytes')  # Extrai apenas "chunk_0"

        # Definição das chaves para Controlo de Estado
        lock_key = f"locks/{ronda}/{chunk_name}.lock"
        aggregated_key = f"outgoing/{ronda}/{chunk_name}_aggregated.bytes"

        # Verificação rápida: o resultado final já existe?
        try:
            s3_client.head_object(Bucket=bucket, Key=aggregated_key)
            print(f"Ficheiro {chunk_name} já foi agregado. A abortar execução duplicada.")
            continue
        except botocore.exceptions.ClientError as e:
            if e.response.get('Error', {}).get('Code') not in ('404', 'NoSuchKey'):
                raise

        # 1. BARREIRA DE SINCRONIZAÇÃO (com paginação)
        prefix = f"incoming/{ronda}/"
        ficheiros_deste_chunk = _list_chunk_files(bucket, prefix, chunk_file)

        if len(ficheiros_deste_chunk) < TOTAL_HOSPITALS:
            print(f"{chunk_name} ({ronda}): Faltam hospitais. Temos {len(ficheiros_deste_chunk)}/{TOTAL_HOSPITALS}.")
            continue

        print(f"SUCESSO! Temos os {TOTAL_HOSPITALS} hospitais para o {chunk_name}.")

        # 2. LOCK ATÓMICO NO S3 (elimina race conditions entre Lambdas concorrentes)
        if not _try_acquire_lock(bucket, lock_key):
            print(f"Lock já adquirido por outra Lambda para {chunk_name}. A abortar.")
            continue

        try:
            # 3. CARREGAMENTO DO CONTEXTO CRIPTOGRÁFICO (com cache em warm starts)
            print("A preparar o ambiente TenSEAL...")
            public_context = _get_public_context(bucket)
            print("Contexto Público FHE pronto na Lambda!")

            # 4. AGREGAÇÃO HOMOMÓRFICA (FedAvg ponderado por num-examples se disponível)
            print(f"A descarregar e a agregar fatias FHE para o {chunk_name}...")
            client_vectors = []
            client_counts = []

            for file_key in ficheiros_deste_chunk:
                s3_response = s3_client.get_object(Bucket=bucket, Key=file_key)
                chunk_bytes = s3_response['Body'].read()
                client_vectors.append(ts.ckks_vector_from(public_context, chunk_bytes))

                raw_count = s3_response.get('Metadata', {}).get('num-examples')
                try:
                    count = int(raw_count) if raw_count is not None else 0
                except ValueError:
                    count = 0
                client_counts.append(count)

            use_weighted = len(client_counts) == len(client_vectors) and all(c > 0 for c in client_counts)

            sum_vector = None
            if use_weighted:
                total_examples = sum(client_counts)
                for vec, count in zip(client_vectors, client_counts):
                    weighted_vec = vec * (count / total_examples)
                    sum_vector = weighted_vec if sum_vector is None else sum_vector + weighted_vec
                avg_vector = sum_vector
                print(f"FedAvg ponderado aplicado com {client_counts} amostras (total={total_examples}).")
            else:
                for vec in client_vectors:
                    sum_vector = vec if sum_vector is None else sum_vector + vec
                avg_vector = sum_vector * (1 / len(client_vectors))
                print(f"FedAvg simples (não ponderado) aplicado com {len(client_vectors)} hospitais.")

            serialized_result = avg_vector.serialize()

            print(f"Upload do resultado final para {aggregated_key}...")
            s3_client.put_object(Bucket=bucket, Key=aggregated_key, Body=serialized_result)
            print(f"Agregação concluída com sucesso para {chunk_name}!")

        except Exception as e:
            print(f"Erro durante a agregação FHE ou S3 IO para {chunk_name}: {str(e)}")
        finally:
            try:
                s3_client.delete_object(Bucket=bucket, Key=lock_key)
            except Exception as del_err:
                print(f"Aviso ao remover lock {lock_key}: {str(del_err)}")

    return {
        'statusCode': 200,
        'body': json.dumps('Processamento de batch S3 concluído.')
    }
