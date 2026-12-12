"""
agent.py — Cliente/Agent para o Passis.

Descobre tools do registry em passis_tools, monta schemas OpenAI,
chama o modelo configurado (padrão gpt-6.1-terra) e despacha tool calls diretamente (in-process).
Substitui context_FuncCalling.py.
"""

import json
import numpy as np
import pandas as pd
from openai import OpenAI
from scipy.spatial.distance import cosine
from dotenv import load_dotenv
import os
import send_msg
import passis_tools
import base64
import PyPDF2

load_dotenv()
client = OpenAI(api_key=os.getenv('OPENAI_API_KEY'))
DEFAULT_MODEL = (os.getenv("OPENAI_MODEL") or "").strip() or "gpt-6.1-terra"
CHAT_REASONING_EFFORT = (os.getenv("OPENAI_REASONING_EFFORT") or "").strip() or "none"
CHAT_VERBOSITY = (os.getenv("OPENAI_VERBOSITY") or "").strip() or "low"


def _chat_kwargs():
    """Parâmetros estilo 'instruct': direto, determinístico e sem prolixidade."""
    kwargs = {
        "model": DEFAULT_MODEL,
        "reasoning_effort": CHAT_REASONING_EFFORT,
        "extra_body": {"verbosity": CHAT_VERBOSITY},
    }
    if CHAT_REASONING_EFFORT == "none":
        kwargs["temperature"] = 0.2
    return kwargs


# ---------------------------------------------------------------------------
# EMBEDDINGS / CONTEXTO
# ---------------------------------------------------------------------------

def create_context(question, df, max_len=1200):
    """Busca contexto semântico por similaridade de embeddings.
    Retorna (texto_contexto, first_item_link)."""
    q_emb = client.embeddings.create(
        input=question, model='text-embedding-3-small'
    ).data[0].embedding

    df = df.copy()
    df["distances"] = df["embeddings"].apply(lambda x: cosine(q_emb, x))

    returns = []
    links = []
    cur_len = 0

    for _, row in df.sort_values('distances').iterrows():
        cur_len += row['n_tokens'] + 4
        if cur_len > max_len:
            break
        returns.append(row["texto"])
        links.append(str(row["tabela"]) + '/' + str(row["index"]))

    first_item = links[0] if links else ""
    return "\n🤖\n".join(returns), first_item


# ---------------------------------------------------------------------------
# OPENAI TOOL SCHEMAS — gerados do REGISTRY
# ---------------------------------------------------------------------------

def get_openai_tools():
    """Retorna a lista de tools no formato OpenAI, gerada do registry."""
    return [entry["schema"] for entry in passis_tools.REGISTRY.values()]


# ---------------------------------------------------------------------------
# DISPATCHER IN-PROCESS
# ---------------------------------------------------------------------------

def call_tool(name, args):
    """Chama a tool diretamente via registry — sem HTTP, sem subprocesso."""
    entry = passis_tools.REGISTRY.get(name)
    if entry is None:
        print("[WARN] Tool desconhecida chamada pelo modelo: '%s'" % name)
        return "Função '%s' não encontrada." % name

    try:
        result = entry["fn"](**args)
        return str(result)
    except Exception as e:
        print("[ERRO] Falha ao executar tool '%s': %s" % (name, e))
        return "Erro ao executar '%s': %s" % (name, str(e))


# ---------------------------------------------------------------------------
# AGENT PRINCIPAL — substitui answer_question + responde_emb
# ---------------------------------------------------------------------------

def responde_mcp(
    pergunta,
    dados,
    threads,
    data_atual,
    hora_atual,
    phone_number_id,
    from_number,
    eh_pergunta=False,
):
    """Entry point. Mesma assinatura de retorno que responde_emb:
    (resposta, first_item, eh_pergunta, messages)"""

    print("--> responde_mcp às %s: %s" % (hora_atual, pergunta))

    # Monta DataFrame de embeddings
    df = pd.DataFrame(dados)
    df['embeddings'] = df['embeddings'].apply(np.array)

    # Busca contexto semântico
    context, first_item = create_context(pergunta, df)
    print("Context:\n" + context + "\n\n")

    # Injeta contexto de sistema nas tools que precisam
    passis_tools.set_context(
        data_atual=data_atual,
        question=pergunta,
        context_text=context,
        wapp_id=from_number,
    )

    # System prompt objetivo (estilo instruct: executa sem reverberar nem enrolar)
    system_prompt = (
        f"Você é o Passis, assistente pessoal direto e objetivo. Hoje é {data_atual}, agora são {hora_atual}.\n"
        "Domínio: memórias pessoais, localização, compromissos (checkins), clima e trânsito.\n\n"
        "REGRAS OBRIGATÓRIAS DE COMPORTAMENTO:\n"
        "- Execute exatamente o que foi pedido, sem acrescentar comentários nem sugestões não solicitadas.\n"
        "- Nunca repita, resuma ou parafraseie a pergunta ou o pedido do usuário.\n"
        "- Sem saudações, introduções ('Claro!', 'Com certeza!', 'Aqui está...') nem despedidas/follow-ups ('Se precisar de algo mais...', 'Quer que eu...?').\n"
        "- Entregue apenas a resposta ou o resultado final, no menor número de palavras possível.\n"
        "- Se uma tool atender ao pedido, chame-a imediatamente sem explicar antes.\n"
        "- Use somente os dados do contexto abaixo ou retornados pelas tools; se não souber, diga em uma frase curta.\n"
        "- Formate para WhatsApp (*negrito*, _itálico_, - para bullets, 1. 2. 3. para listas). Nunca use HTML nem Markdown (#, **, links [a](b)).\n\n"
        "Informações pessoais relevantes:\n"
        f"<< >>\n{context}\n"
    )

    messages = [{"role": "system", "content": system_prompt}]

    # Carrega histórico de threads
    try:
        for thread in reversed(threads):
            try:
                messages.append(json.loads(thread[0], strict=False))
            except json.JSONDecodeError as e:
                print("Erro de decodificação JSON: %s" % e)
    except Exception:
        pass

    messages.append({"role": "user", "content": pergunta})
    print("mensagens:\n", messages)

    try:
        # 1ª chamada ao modelo com as tools
        openai_tools = get_openai_tools()
        completion = client.chat.completions.create(
            **_chat_kwargs(),
            messages=messages,
            tools=openai_tools,
            tool_choice="auto",
        )

        tool_calls = completion.choices[0].message.tool_calls
        print("Tool calls detectadas:", tool_calls)

        # Se não houve tool calls, retorna direto
        if not tool_calls:
            return (
                completion.choices[0].message.content,
                first_item,
                eh_pergunta,
                messages,
            )

        # Sinaliza ao usuário que está processando
        send_msg.send_wapp_msg(
            phone_number_id, from_number, "⏳ _Avaliando pra você.._"
        )

        # Adiciona mensagem do assistente com as tool_calls (obrigatório pela API)
        messages.append(completion.choices[0].message.model_dump(exclude_unset=True))

        # Despacha cada tool call
        for tc in tool_calls:
            args = json.loads(tc.function.arguments or "{}")
            print("[tool] Chamando '%s' com args=%s" % (tc.function.name, args))

            output = call_tool(tc.function.name, args)
            print("[tool] Saída de '%s':\n%s\n" % (tc.function.name, output))

            # Trata sinal especial de registra_Memoria
            if output == "__REGISTRAR_MEMORIA__":
                eh_pergunta = True
                output = (
                    "Peça confirmação em uma frase curta e direta, listando apenas "
                    "os dados exatos que serão salvos."
                )

            # Role correto: "tool" (não "assistant" como no código original)
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": output,
            })

        # 2ª chamada com os resultados das tools
        second_response = client.chat.completions.create(
            **_chat_kwargs(),
            messages=messages,
        )

        print('\n\n **_dentro do if que chama funcao_** \n\n')
        return (
            second_response.choices[0].message.content,
            first_item,
            eh_pergunta,
            messages,
        )

    except Exception as e:
        print('Erro em responde_mcp: ', e)
        send_msg.send_wapp_msg(
            phone_number_id, from_number, "Aconteceu algo errado 🫤"
        )
        return "", first_item, eh_pergunta, messages


# ---------------------------------------------------------------------------
# AUDIO (mantido do original)
# ---------------------------------------------------------------------------

def audio_transcription(file_path="arquivo.mp3", transcription_client=None):
    transcription_client = transcription_client or client
    if not file_path or not os.path.exists(file_path):
        file_path = "arquivo.ogg" if os.path.exists("arquivo.ogg") else "arquivo.mp3"

    with open(file_path, "rb") as audio_file:
        # Áudios de voz do WhatsApp vêm em Ogg/Opus (.ogg), suportado nativamente pelo whisper-1.
        # O gpt-4o-mini-transcribe rejeita containers Ogg/Opus ou arquivos com extensão trocada.
        if file_path.endswith((".ogg", ".oga", ".opus")):
            transcription = transcription_client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file
            )
            return transcription.text

        try:
            transcription = transcription_client.audio.transcriptions.create(
                model="gpt-4o-mini-transcribe",
                file=audio_file
            )
            return transcription.text
        except Exception as e:
            print(f"[audio_transcription] Fallback para whisper-1: {e}")
            audio_file.seek(0)
            transcription = transcription_client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file
            )
            return transcription.text

def analyze_image(image_path):
    try:
        with open(image_path, "rb") as image_file:
            base64_image = base64.b64encode(image_file.read()).decode('utf-8')
        
        response = client.chat.completions.create(
            model=DEFAULT_MODEL,
            reasoning_effort="low",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Analise a imagem em anexo. Sugira um título (curto) e uma descrição detalhada para que ela possa ser salva em um repositório de documentos. Responda estritamente neste formato:\nTítulo: [seu titulo]\nDescrição: [sua descricao]"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{base64_image}"
                            }
                        }
                    ]
                }
            ],
            max_completion_tokens=2000
        )
        return response.choices[0].message.content
    except Exception as e:
        print("Erro na analise de imagem:", e)
        return "Título: Imagem recebida\nDescrição: Erro ao analisar imagem."

def analyze_pdf(pdf_path):
    try:
        texto_extraido = ""
        with open(pdf_path, "rb") as f:
            leitor = PyPDF2.PdfReader(f)
            for i in range(min(5, len(leitor.pages))):
                texto = leitor.pages[i].extract_text()
                if texto:
                    texto_extraido += texto + "\n"
                
        response = client.chat.completions.create(
            model=DEFAULT_MODEL,
            reasoning_effort="low",
            messages=[
                {
                    "role": "user",
                    "content": f"Analise o seguinte texto extraído das primeiras páginas de um arquivo PDF. Sugira um título (curto) e uma descrição detalhada para que ele possa ser salvo em um repositório de documentos. Responda estritamente neste formato:\nTítulo: [seu titulo]\nDescrição: [sua descricao]\n\nTexto do PDF:\n{texto_extraido[:3000]}"
                }
            ],
            max_completion_tokens=2000
        )
        return response.choices[0].message.content
    except Exception as e:
        print("Erro na analise de PDF:", e)
        return "Título: Documento PDF\nDescrição: Erro ao analisar conteúdo do PDF."
