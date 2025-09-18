import os
import asyncio
import json
import base64
import websockets
import audioop
import io
from pydub import AudioSegment
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import Response
from dotenv import load_dotenv
from twilio.rest import Client
from prompt import LLM_PROMPT
from groq import Groq
from elevenlabs.client import ElevenLabs
from twilio.twiml.voice_response import VoiceResponse, Connect
from pydantic import BaseModel
from fastapi import HTTPException
from fastapi.responses import HTMLResponse

load_dotenv()

GROQ_API = os.getenv("GROQ_API_KEY")
DEEPGRAM_API = os.getenv("DEEPGRAM_API_KEY")
ELEVENLABS_API = os.getenv("ELEVENLABS_API_KEY")
NGROK_WS_URL = os.getenv("NGROK_WS_URL")
TWILIO_SID = os.getenv("TWILIO_SID")
TWILIO_AUTH = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_PHONE = os.getenv("TWILIO_PHONE")
NGROK_URL = os.getenv("NGROK_URL")

app = FastAPI()

class TTSHandler:
    def __init__(self, voice_id="UgBBYS2sOqTuMpoF3BR0", model="eleven_multilingual_v2"):
        self.client = ElevenLabs(api_key=ELEVENLABS_API)
        self.voice_id = voice_id
        self.model = model
        self.queue = asyncio.Queue()
        self.buffer = ""
        self.active = True
        self.outgoing_queue = asyncio.Queue()
        asyncio.create_task(self.process_queue())

    def split_chunks(self, text):
        import re
        chunks = re.split(r'([.!?]+\s*)', text)
        speech_chunks, current = [], ""
        for i in range(0, len(chunks), 2):
            if i < len(chunks):
                sentence = chunks[i]
                punct = chunks[i + 1] if i + 1 < len(chunks) else ""
                current += sentence + punct
                if punct.strip() or len(current) > 100:
                    if current.strip():
                        speech_chunks.append(current.strip())
                        current = ""
        if current.strip():
            speech_chunks.append(current.strip())
        return speech_chunks

    async def stream_text(self, chunk):
        self.buffer += chunk
        if any(p in chunk for p in ".!?"):
            chunks = self.split_chunks(self.buffer)
            for c in chunks[:-1]:
                print(f"[TTS] Queueing sentence for audio synthesis: '{c}'")
                await self.queue.put(c)
            self.buffer = chunks[-1] if chunks else ""

    async def finish_stream(self):
        if self.buffer.strip():
            print(f"[TTS] Queueing final buffer for audio synthesis: '{self.buffer.strip()}'")
            await self.queue.put(self.buffer.strip())
            self.buffer = ""

    # In TTSHandler class, replace the process_queue method with this:
    async def process_queue(self):
        while self.active:
            try:
                text = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                if not text.strip():
                    self.queue.task_done()
                    continue
                
                print(f"[TTS-PROCESSOR] Dequeued sentence: '{text}'")
                try:
                    audio_generator = await asyncio.to_thread(
                        self.client.text_to_speech.convert,
                        text=text,
                        voice_id=self.voice_id,
                        model_id=self.model,
                        output_format="pcm_24000" 
                    )
                    wav_bytes = b"".join([chunk for chunk in audio_generator])
                    
                    if wav_bytes:
                        audio_segment = AudioSegment(data=wav_bytes, sample_width=2, frame_rate=24000, channels=1)
                        
                        # Resample to 8kHz mono
                        resampled_segment = audio_segment.set_frame_rate(8000).set_channels(1)
                        
                        # Create an in-memory file-like object to hold the exported audio
                        buffer = io.BytesIO()
                        resampled_segment.export(buffer, format="mulaw", codec="pcm_mulaw")
                        mulaw_bytes = buffer.getvalue()
                        
                        # Now, base64 encode the CORRECT mulaw format
                        audio_b64 = base64.b64encode(mulaw_bytes).decode("utf-8")
                        
                        # --- (Optional) Add a debug print to see the payload size ---
                        # print(f"[TTS-PROCESSOR] Payload size: {len(audio_b64)} bytes")
                        
                        await self.outgoing_queue.put(audio_b64)
                        print("[TTS-PROCESSOR] Successfully generated and ENCODED audio, placed in outgoing queue.")
                except Exception as e:
                    print(f"TTS Error: {e}")
                finally:
                    self.queue.task_done()
            except asyncio.TimeoutError:
                continue
        
        def stop(self):
            self.active = False

# ---------------- LLM Handler (Corrected with Logging) ---------------- #
class LLMHandler:
    def __init__(self, tts_handler=None):
        self.client = Groq(api_key=GROQ_API)
        self.model = "llama-3.1-8b-instant"
        self.prompt = LLM_PROMPT
        self.tts_handler = tts_handler

    async def process_response(self, message):
        print(f"\n[LLM] Received transcript for processing: '{message}'")
        try:
            completion = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": self.prompt},
                    {"role": "user", "content": message}
                ],
                temperature=0.7,
                max_completion_tokens=1000,
                top_p=1,
                stream=True,
            )
            
            for chunk in completion:
                token = chunk.choices[0].delta.content or ""
                if token and self.tts_handler:
                    await self.tts_handler.stream_text(token)
            
            if self.tts_handler:
                await self.tts_handler.finish_stream()
            print("[LLM] Finished streaming to TTS handler.")

        except Exception as e:
            print(f"LLM Error: {e}")

# ---------------- STT Handler (Corrected) ---------------- #
class STTHandler:
    def __init__(self, api_key: str, llm_handler: LLMHandler):
        self.api_key = api_key
        self.deepgram_ws = None
        self.outbox = asyncio.Queue()
        self.llm_handler = llm_handler

    async def connect(self):
        try:
            headers = { "Authorization": f"Token {self.api_key}" }
            self.deepgram_ws = await websockets.connect(
                "wss://api.deepgram.com/v1/listen?encoding=linear16&sample_rate=8000",
                extra_headers=headers
            )
            print("Connected to Deepgram")
            
            asyncio.create_task(self.deepgram_sender())
            asyncio.create_task(self.deepgram_listener())
        except Exception as e:
            print(f"Failed to connect to Deepgram: {e}")

    async def deepgram_sender(self):
        while True:
            try:
                chunk = await self.outbox.get()
                if chunk is None: break
                if self.deepgram_ws:
                    pcm16 = audioop.ulaw2lin(chunk, 2)
                    await self.deepgram_ws.send(pcm16)
            except Exception as e:
                print(f"Deepgram sender error: {e}")
                break

    async def deepgram_listener(self):
        if not self.deepgram_ws: return
        try:
            async for message in self.deepgram_ws:
                try:
                    dg_json = json.loads(message)
                    if "channel" in dg_json:
                        transcript = dg_json["channel"]["alternatives"][0]["transcript"]
                        if transcript.strip() and dg_json.get("is_final", False):
                            print(f"Final transcript: {transcript}")
                            asyncio.create_task(self.llm_handler.process_response(transcript))
                except Exception as e:
                    print(f"Transcript processing error: {e}")
        except Exception as e:
            print(f"Deepgram listener error: {e}")

    async def handle_twilio_message(self, message, stream_sid):
        try:
            data = json.loads(message)
            if data["event"] == "start":
                print(f"Twilio event: start - Stream SID: {data['streamSid']}")
            elif data["event"] == "media":
                chunk = base64.b64decode(data["media"]["payload"])
                await self.outbox.put(chunk)
            elif data["event"] == "stop":
                print("Twilio event: stop")
                return False
        except Exception as e:
            print("Error handling Twilio message:", e)
        return True

    async def close(self):
        await self.outbox.put(None)
        if self.deepgram_ws:
            await self.deepgram_ws.close()

    """ API Routes for Twilio Integration """

@app.websocket("/ws/{call_sid}")
async def websocket_endpoint(ws: WebSocket, call_sid: str):
    await ws.accept()
    print(f"WebSocket connection accepted for call: {call_sid}")
    
    tts_handler = TTSHandler()
    llm_handler = LLMHandler(tts_handler=tts_handler)
    stt_handler = STTHandler(api_key=DEEPGRAM_API, llm_handler=llm_handler)
    
    stream_sid_holder = {"sid": None}

    try:
        await stt_handler.connect()
        
        async def handle_outgoing_audio():
            while True:
                try:
                    audio_b64 = await tts_handler.outgoing_queue.get()
                    print("[TWILIO-SENDER] Dequeued audio from TTS. Preparing to send to Twilio.")
                    if stream_sid_holder["sid"] is None:
                        print("[TWILIO-SENDER] Waiting for streamSid before sending audio...")
                        continue

                    msg = {
                        "event": "media",
                        "streamSid": stream_sid_holder["sid"],
                        "media": {"payload": audio_b64}
                    }
                    await ws.send_text(json.dumps(msg))
                    print("[TWILIO-SENDER] Sent audio payload to Twilio.")
                except Exception as e:
                    print(f"Outgoing audio error: {e}")
                    break

        async def handle_incoming_messages():
            try:
                while True:
                    message = await ws.receive_text()
                    if stream_sid_holder["sid"] is None:
                        data = json.loads(message)
                        if data["event"] == "start":
                            stream_sid_holder["sid"] = data["streamSid"]
                    
                    should_continue = await stt_handler.handle_twilio_message(message, stream_sid_holder["sid"])
                    if not should_continue:
                        break
            except WebSocketDisconnect:
                print(f"WebSocket disconnected for call {call_sid}")
            except Exception as e:
                print(f"Incoming message error: {e}")

        outgoing_task = asyncio.create_task(handle_outgoing_audio())
        incoming_task = asyncio.create_task(handle_incoming_messages())
        
        await asyncio.gather(incoming_task, outgoing_task, return_exceptions=True)
        
    except WebSocketDisconnect:
        print(f"WebSocket disconnected for call {call_sid}")
    except Exception as e:
        print(f"WebSocket error: {e}")
    finally:
        tts_handler.stop()
        await stt_handler.close()
        print(f"Cleanup completed for call {call_sid}")

 
@app.post("/twilio/webhook")
async def twilio_webhook(request: Request):
    print("`Twilio webhook requesed")
    form = await request.form()
    call_sid = form.get("CallSid")
    print(f"Webhook called for CallSid: {call_sid}")
    
    response = VoiceResponse()
    connect = Connect()
    
    base_ws_url = NGROK_WS_URL.rstrip('/')
    ws_url = f"{base_ws_url}/{call_sid}"
    print(f"Connecting to WebSocket: {ws_url}")
    
    connect.stream(url=ws_url)
    response.append(connect)
    
    return Response(content=str(response), media_type="application/xml")

class CallRequest(BaseModel):
    number: str

 
@app.post("/twilio/start_call")
async def start_call(call_request: CallRequest, request: Request):
    """
    Receives a request with a 'number' and initiates an outbound call.
    """
    number = call_request.number
    
    if not number:
        raise HTTPException(status_code=400, detail="number is required")
    webhook_url = NGROK_URL + "/twilio/webhook"
    
    try:
        # webhook_url = str(request.url_for('twilio_webhook'))
        
        print(f"Initiating call from {TWILIO_PHONE} to {number}")

        twilio_client = Client(TWILIO_SID, TWILIO_AUTH)

        call = twilio_client.calls.create(
            method="POST",
            to=number,
            from_=TWILIO_PHONE,
            url=webhook_url
            # machine_detection="Enable",
        )
        
        print(f"Call initiated with SID: {call.sid}")
        return HTMLResponse(f"<CallSid>{call.sid}</CallSid>")

    except Exception as e:
        print(f"Error initiating call: {e}")
        raise HTTPException(status_code=500, detail=str(e))
