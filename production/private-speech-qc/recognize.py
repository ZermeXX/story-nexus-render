import json, os, re, subprocess, sys, wave, hashlib
from pathlib import Path
import numpy as np
import torch
from faster_whisper import WhisperModel
from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor
from huggingface_hub import snapshot_download
from num2words import num2words
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

root=Path(os.environ['RUNNER_TEMP'])/'voynich-qc'
wav=root/'master.wav'
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
expected='109f6f07430bca5ac7213e4c58d7c91897a5d1b880833a9cd417386eaa79c226'
assert sha(wav)==expected
with wave.open(str(wav),'rb') as w:
    pcm={'sample_rate':w.getframerate(),'channels':w.getnchannels(),'sample_width':w.getsampwidth(),'samples':w.getnframes()}
    assert pcm=={'sample_rate':48000,'channels':1,'sample_width':2,'samples':60355540},pcm
duration=pcm['samples']/pcm['sample_rate']
audio=np.frombuffer(subprocess.check_output(['ffmpeg','-nostdin','-v','error','-i',str(wav),'-ac','1','-ar','16000','-f','f32le','-']),dtype=np.float32).copy()
threads=min(4,os.cpu_count() or 2)
torch.set_num_threads(threads)
small_path=snapshot_download('Systran/faster-whisper-small')
whisper=WhisperModel(small_path,device='cpu',compute_type='int8',cpu_threads=threads,num_workers=1)
segments,info=whisper.transcribe(audio,language='en',task='transcribe',beam_size=5,word_timestamps=True,condition_on_previous_text=False,vad_filter=False)
segments=[{'start':s.start,'end':s.end,'text':s.text,'words':[{'word':w.word,'start':w.start,'end':w.end,'probability':w.probability} for w in (s.words or [])]} for s in segments]
del whisper
assert segments and all(s['words'] for s in segments),'Whisper returned no words for a segment'
print('WHISPER_SMALL_COMPLETE',flush=True)
ctc_path=snapshot_download('facebook/wav2vec2-base-960h')
processor=Wav2Vec2Processor.from_pretrained(ctc_path,local_files_only=True)
model=Wav2Vec2ForCTC.from_pretrained(ctc_path,local_files_only=True).eval()
tok=processor.tokenizer
blank=model.config.pad_token_id
sep=tok.convert_tokens_to_ids('|')
def norm(w):
    w=re.sub(r"(?<=\d),(?=\d)",'',w.upper().replace('’',"'"))
    w=re.sub(r'\d+',lambda m:num2words(int(m[0])).upper(),w)
    return re.sub(r"[^A-Z']+",' ',w).strip()
def align(s):
    # CTC forced alignment of the independently recognized utterance, not a claim of script completeness.
    a=max(0,int((s['start']-.25)*16000)); b=min(len(audio),int((s['end']+.25)*16000))
    words=s['words']; targets=[]; owners=[]
    for idx,w in enumerate(words):
        clean=norm(w['word'])
        if not clean:continue
        if targets:targets.append(sep);owners.append(-1)
        for c in clean.replace(' ','|'):
            targets.append(tok.convert_tokens_to_ids(c));owners.append(idx if c!='|' else -1)
    if not targets or tok.unk_token_id in targets or b-a<400:return 'unsupported'
    inp=processor(audio[a:b],sampling_rate=16000,return_tensors='pt').input_values
    with torch.inference_mode(): lp=model(inp).logits[0].log_softmax(-1).numpy()
    T,V=lp.shape; L=len(targets)
    if T<L:return 'too_short'
    states=np.full(2*L+1,blank,np.int64);states[1::2]=targets
    K=len(states); skip=np.zeros(K,bool);skip[2:]=(states[2:]!=blank)&(states[2:]!=states[:-2])
    dp=np.full(K,-np.inf,np.float32);dp[0]=lp[0,blank];dp[1]=lp[0,states[1]]
    back=np.zeros((T,K),np.uint8)
    for t in range(1,T):
        stay=dp
        step=np.r_[-np.inf,dp[:-1]]
        jump=np.r_[-np.inf,-np.inf,dp[:-2]];jump[~skip]=-np.inf
        cand=np.stack([stay,step,jump]); k=np.argmax(cand,axis=0);back[t]=k
        dp=cand[k,np.arange(K)]+lp[t,states]
    state=K-1 if dp[-1]>=dp[-2] else K-2
    if not np.isfinite(dp[state]):return 'no_path'
    paths=[[] for _ in words]
    for t in range(T-1,-1,-1):
        if state%2:
            j=state//2;owner=owners[j]
            if owner>=0:paths[owner].append((t,float(lp[t,states[state]])))
        if t:state-=int(back[t,state])
    if state not in (0,1):return 'invalid_path'
    for w,frames in zip(words,paths):
        if frames:
            ts=[x[0] for x in frames]
            # model convolution stride 320 samples; frame covers 400 samples
            w['ctc_start']=(a+min(ts)*320)/16000
            w['ctc_end']=min(duration,(a+max(ts)*320+400)/16000)
            w['ctc_mean_logprob']=float(np.mean([x[1] for x in frames]))
    return 'ok'
for s in segments:
    s['ctc_status']=align(s)
result={'master_sha256':expected,'pcm':pcm,'duration':duration,'asr_model':'Systran/faster-whisper-small','asr_revision':Path(small_path).name,'ctc_model':'facebook/wav2vec2-base-960h','ctc_revision':Path(ctc_path).name,'ctc_basis':'independent Whisper utterance text','segments':segments}
data=json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()
pub=serialization.load_pem_public_key(Path(__file__).with_name('result-pub.pem').read_bytes())
key=AESGCM.generate_key(bit_length=256);nonce=os.urandom(12)
wrapped=pub.encrypt(key,padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
encrypted=AESGCM(key).encrypt(nonce,data,b'Histoviva-private-qc-v1')
out=root/'sealed'; out.mkdir()
(out/'qc.aesgcm').write_bytes(nonce+encrypted)
(out/'key.rsa').write_bytes(wrapped)
print('CTC_COMPLETE',sum(s['ctc_status']=='ok' for s in segments),len(segments),flush=True)
