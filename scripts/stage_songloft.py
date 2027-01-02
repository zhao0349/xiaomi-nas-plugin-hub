"""Stage the pinned Songloft ARM64 service and Hub's adapted MIoT plugin."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "upstreams.lock.json"


def engine_patches(spec: dict) -> list[Path]:
    return [ROOT / name for name in (spec["patch"], *spec.get("additionalPatches", []))]


def _verify(path: Path, expected: str):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected:
        raise RuntimeError(f"SHA-256 mismatch for {path.name}: expected {expected}, got {digest}")


def _download(url: str, digest: str, destination: Path):
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/catalog-builder"})
    with urllib.request.urlopen(request, timeout=180) as response, destination.open("wb") as out:
        shutil.copyfileobj(response, out)
    _verify(destination, digest)


def _extract(archive: Path, destination: Path, *, engine=False):
    # GitHub wraps a source snapshot in one directory. Only the Go source,
    # embedded data and module manifests go into the engine's build directory.
    with tarfile.open(archive, "r:gz") as tar:
        for entry in tar:
            if not entry.isfile():
                continue
            relative = Path(*entry.name.split("/")[1:])
            if engine and relative.parts[0] not in {"internal", "pkg", "go.mod", "go.sum", "main.go", "web_embed_lite.go"}:
                continue
            target = destination / relative
            if not target.resolve().is_relative_to(destination.resolve()):
                raise ValueError(f"Unsafe archive path: {entry.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)


def _build_engine(spec: dict, dest: Path, work: Path):
    go = shutil.which("go")
    if not go:
        raise RuntimeError(f"Building Songloft requires {spec['goToolchain']}")
    env = dict(os.environ, GOOS="linux", GOARCH="arm64", GOARM64="v8.0", CGO_ENABLED="0",
               GOENV="off", GOWORK="off", GOFLAGS="", GOEXPERIMENT="", GOTOOLCHAIN="local")
    version = subprocess.check_output([go, "version"], env=env, text=True)
    if spec["goToolchain"] not in version.split():
        raise RuntimeError(f"Building Songloft requires {spec['goToolchain']}; found {version.strip()}")
    src = work / "src"
    for component, dir_path in ((spec, src), (spec["tagModule"], src / "pkg/tag")):
        archive = work / "source.tgz"
        _download(component["archive"], component["archiveSha256"], archive)
        _extract(archive, dir_path, engine=component is spec)
    for patch in engine_patches(spec):
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(patch)], cwd=src, check=True)
    flags = (f"-s -w -buildid= -X songloft/internal/version.Version={spec['version'].lstrip('v')} "
             f"-X songloft/internal/version.GitCommit={spec['commit']} -X songloft/internal/version.BuildType=hub-lite")
    subprocess.run([go, "build", "-trimpath", "-buildvcs=false", "-tags", "lite", "-ldflags=" + flags,
                    "-o", str(dest.resolve()), "."], cwd=src, env=env, check=True)


def _adapt_miot_login(script: str) -> str:
    # Anchors in the SHA-256 pinned bundle. Keep the SDK cookie parser, Xiaomi
    # signing functions and Mina client setup, including its renewal callback.
    methods = (
        ("async getQRCode(){", "async startPolling(){",
         "async getQRCode(){return hubGetQRCode(this)}async poll(){return hubPollQR(this)}"),
        ("async exchangeToken(e,t,i){", "updateState(e,t){",
         "async exchangeToken(e,t,i){return hubExchangeQr(this,new ke,gi,$i,e,t,i)}"),
        ("async exchangeServiceToken(e,t,i){", "async verifyTicket(e){",
         "async exchangeServiceToken(e,t,i){return hubExchangeServiceToken(this,e,t,i,Oi,As,$i,Jo)}"),
        ("async ensureXiaomiIOToken(e,t){", "async buildDeviceInfoFromLocal(e){",
         "async ensureXiaomiIOToken(e,t){return hubEnsureXiaomiIO(this,e,t,(p,u)=>new ke().refreshByPassToken(p,u,me))}"),
        ("async validateToken(){", "buildApiCookies(){",
         "async validateToken(){try{await hubVerifySpeaker(this,$i);return true}"
         "catch(err){this.hubValidationDenied=err.message===\"QR_HTTP_401\";return false}}"),
        ("async setToken(e,t,i){", "async startQRCodeLogin(e){",
         "async setToken(e,t,i,c,d){return hubSetToken(this,new ke,gi,$i,t,i,c,d)}"),
        ("async startQRCodeLogin(e){", "async getAuthStatus(e){",
         "async startQRCodeLogin(e){return hubStartQr(this,e,new Sa)}"
         "async pollQRCode(e){return hubPollQrLogin(this,e)}"),
    )
    for start, end, replacement in methods:
        if script.count(start) != 1 or script.count(end) != 1:
            raise ValueError("Pinned MIoT authentication source does not match: " + start)
        begin = script.index(start)
        script = script[:begin] + replacement + script[script.index(end, begin):]
    # The pinned SDK has four writers of its shared accounts.json. Serialize
    # every read/modify/write, including account removal and device edits.
    for anchor, body in (
        ("async addAccount(e){let t=await this.getAccounts();", 'return hubEditAccount(this,"add",e.id,e)'),
        ("async updateAccount(e,t){let i=await this.getAccounts(),", 'return hubEditAccount(this,"update",e,t)'),
        ("async removeAccount(e){let t=await this.getAccounts(),", 'await hubEditAccount(this,"remove",e);await this.removePlaylistProgressByAccount(e)'),
        ("async updateDevice(e,t,i){let n=await this.getAccounts(),", 'return hubEditAccount(this,"device",e,i,t)'),
    ):
        if script.count(anchor) != 1:
            raise ValueError("Pinned MIoT account store method does not match: " + anchor)
        start = script.index("{", script.index(anchor)) + 1
        script = script[:start] + body + script[script.index("}async ", start):]

    hooks = (
        # A discovered cloud device list merges with the *current* user's
        # volume/alias/settings, not the cached list from before another edit.
        ("async updateDeviceList(e,t){let i=await this.configManager.getAccount(e);",
         'async updateDeviceList(e,t){return hubEditAccount(this.configManager,"merge",e,i=>{'),
        ("await this.configManager.updateAccount(e,{devices:s})}",
         "return {devices:s}})}"),
        # MIoT exchange failure may fall back to Mina on the same binding, but
        # never dispatch to a speaker on a binding replaced during the wait.
        ("await s.textToSpeech(t,i,{...r,isCurrent:n})",
         "await s.textToSpeech(t,i,{...r,isCurrent:()=>this.accountManager.getMinaClient(e)===s&&n?.()!==false})"),
        ("async deleteAccount(e){this.minaClients.delete(e),await this.configManager.removeAccount(e)}",
         "async deleteAccount(e){await hubEndSession(this,e,true)}"),
        ('this.minaClients.delete(e),await this.configManager.updateAccount(e,{services:{},pass_token:""})',
         "await hubEndSession(this,e,false)"),
        ("async refreshServiceTokenByPassToken(e,t,i){", "async refreshServiceTokenByPassToken(e,t,i){let epoch=hubEpoch(this.configManager,e);"),
        ("async autoLoginAccount(e){", "async autoLoginAccount(e){let tried=false;"),
        (",await this.refreshServiceTokenByPassToken(e,t.pass_token,t.user_id)){console.log(`[auth] autoLoginAccount:",
         ",tried=true,await this.refreshServiceTokenByPassToken(e,t.pass_token,t.user_id)){console.log(`[auth] autoLoginAccount:"),
        ("await this.autoLoginWithToken(e,t.user_id,i.service_token,i.ssecurity,i.expires_at)){console.log(`[auth] autoLoginAccount:",
         "await this.autoLoginWithToken(e,t.user_id,i.service_token,i.ssecurity,i.expires_at,!tried)){console.log(`[auth] autoLoginAccount:"),
        ("async autoLoginWithToken(e,t,i,n,s){", "async autoLoginWithToken(e,t,i,n,s,cold){let epoch=hubEpoch(this.configManager,e);"),
        ("if(!await r.validateToken())return!1;",
         "if(!await r.validateToken())return !!(cold&&r.hubValidationDenied&&await hubColdRejected(this,e,t,i,epoch));"),
        # Preserve the initiating client and cookie on each attempt. A late 401
        # for a replaced account/client must not invalidate the new binding.
        ("async doGetRequest(e){let t=", "async doGetRequest(e){let sent=this.hubCurrent?.()||this,t="),
        ("if(i.status===401)if(this.onTokenExpired)", "if(i.status===401)if(hubMarkRejected(this,sent,t.Cookie)&&this.onTokenExpired)"),
        ("t.Cookie=this.buildApiCookies();try{i=", "sent=this.hubCurrent?.()||this;t.Cookie=this.buildApiCookies();try{i="),
        ("if(i.status===401)return null}else return null;else return null;",
         "if(i.status===401){hubMarkRejected(this,sent,t.Cookie);return null}}else return null;else return null;"),
        ("async doPostRequest(e,t,i=\"\",n,s,r){", "async doPostRequest(e,t,i=\"\",n,s,r){let sent=this.hubCurrent?.()||this;"),
        ("HTTP POST got 401, refreshing token`),this.onTokenExpired)", "HTTP POST got 401, refreshing token`),hubMarkRejected(this,sent,o.Cookie)&&this.onTokenExpired)"),
        ("o.Cookie=this.buildApiCookies();try{u=", "sent=this.hubCurrent?.()||this;o.Cookie=this.buildApiCookies();try{u="),
        ("if(u.status===401)return i&&songloft.log.warn", "if(u.status===401)return hubMarkRejected(this,sent,o.Cookie),i&&songloft.log.warn"),
        ("async doGetLatestAskFromXiaoai(e,t){let i=", "async doGetLatestAskFromXiaoai(e,t){let sent=this.hubCurrent?.()||this,cookie=this.buildApiCookies(),i="),
        ("Cookie:this.buildApiCookies()+`; deviceId=${e}`", "Cookie:cookie+`; deviceId=${e}`"),
        ('doGetLatestAskFromXiaoai 401 token expired"),this.onTokenExpired&&',
         'doGetLatestAskFromXiaoai 401 token expired"),hubMarkRejected(this,sent,cookie)&&this.onTokenExpired&&'),
        ("await this.refreshToken(e)&&this.accountManager.getMinaClient(e)",
         "await hubRefreshRejected(this,e)&&this.accountManager.getMinaClient(e)"),
        ("let s=i.isTokenValid();return{id:e,logged_in:!0", "let s=!i.hubRejected&&i.isTokenValid();return{id:e,logged_in:!0"),
        (".validateToken()?(await this.setupMinaClient(e,s.tokenInfo),await this.saveTokenInfo(e,s.tokenInfo),!0)",
         ".validateToken()?await hubCommitRenewal(this,e,t,s,epoch)"),
        # Reuse the normal callback after a restart too. It updates the client
        # which made the rejected request before that request retries.
        ("let o=e;return r.setOnTokenExpired(async()=>this.handleTokenExpired(o)),"
         "this.accountManager.setMinaClient(e,r),await this.accountManager.setAccountLoggedIn(e,r.getTokenInfo()),!0",
         "return this.setupMinaClient(e,r.getTokenInfo(),undefined,{epoch,cached:i})"),
        ("async setupMinaClient(e,t){", "async setupMinaClient(e,t,qrPass,expected,method){"),
        ("this.accountManager.setMinaClient(e,i),await this.accountManager.setAccountLoggedIn(e,t)",
         "i.hubCurrent=()=>this.accountManager.getMinaClient(e);"
         "return hubSaveQrAccount(this.configManager,e,t,qrPass,expected,committed=>{"
         "i.updateTokenInfo(committed);this.accountManager.setMinaClient(e,i);if(qrPass&&!expected)this.lastReloginTime.delete(e)},method)"),
        ('let n=qt(i),{account_id:s,user_id:r,pass_token:o}=n;if(!r||!o)return m({success:!1,error:"user_id and pass_token are required"});let u=s||r,l=await e.setToken(u,o,r);return m({success:!0,...l})',
         'let n=qt(i),{account_id:s,user_id:r,pass_token:o,c_user_id:c,device_id:d}=n;if(!r||!o)return m({success:!1,error:"QR_INVALID"});let u=s||r,l=await e.setToken(u,o,r,c,d);return m({success:!0,...l})'),
        ('a.post("/auth/qrcode/poll",',
         'a.post("/auth/qrcode/cancel",async i=>{hubCancelQr(e,qt(i).account_id);return m({success:true})}),'
         'a.post("/auth/qrcode/poll",'),
        ("for(let[e,t]of this.qrLogins)t.stopPolling();",
         "for(let e of this.qrLogins.keys())hubCancelQr(this,e);"),
    )
    for anchor, replacement in hooks:
        if script.count(anchor) != 1:
            raise ValueError("Pinned MIoT authentication source does not match: " + anchor)
        script = script.replace(anchor, replacement)
    return script


def _adapt_miot(spec: dict, original: Path, dest: Path):
    _verify(original, spec["sha256"])
    with zipfile.ZipFile(original) as source:
        members = {name: source.read(name) for name in source.namelist()}
    manifest = json.loads(members["plugin.json"])
    script = members[manifest["main"]].decode("utf-8")
    patches = [ROOT / name for name in (spec["patch"], *spec.get("additionalPatches", []))]
    patch = "\n".join(path.read_text(encoding="utf-8") for path in patches)
    # Pinned upstream minifier names: i = previous, e = current, n = song, s = elapsed.
    # Add one branch to observeTailLoop; the remaining upstream algorithm is unchanged.
    prefix = '"use strict";(()=>{'
    anchor = "let s=(t-i.sampledAt)/1e3;if(s<=0||s>(za+Aa)/1e3||i.position-e.position<fi"
    if not script.startswith(prefix) or script.count(anchor) != 1:
        raise ValueError("Pinned MIoT observeTailLoop source does not match")
    branch = ("if(hubNativeTailWrapped(this.hubStream,i,e,s)||"
              "hubShortTrackWrapped(i,e,(n.duration-this.streamSeekOffsetSec)/this.playbackSpeed,s))return true;")
    script = _adapt_miot_login(script)
    login_sdk = ("const hubParseSetCookie=Bt,hubExtractNumber=tu,hubClientSign=au,"
                 "hubAppendQuery=iu,hubResolveUrl=Md;")
    script = prefix + "\n" + login_sdk + "\n" + patch + "\n" + script[len(prefix):].replace(
        anchor, anchor.replace(";if(s<=0", ";" + branch + "if(s<=0"))
    # Upstream handlers/playlist.ts. Route only a new playback context through
    # one fresh physical query, leaving normal five-second cache sharing intact.
    status_hooks = (
        ("async function dn(a,e,t,i){",
         "async function dn(a,e,t,i){return hubReadPlayerStatus(a,e,t,i,dt,Ka,Qa,hubBaseStatus,Zm)}"
         "async function hubBaseStatus(a,e,t,i){"),
        ('function B(a,e,t){let i=a+":"+e,n=dt.get(i);',
         'function B(a,e,t){let i=a+":"+e,n=dt.get(i);'
         'if(t.state!==undefined||t.position!==undefined)hubStatusContexts.delete(i);'),
        ("async function Zm(a,e,t,i){let n=a.getStatus(),",
         "async function Zm(a,e,t,i,hubVerify=false){let hubSongId=0,hubContext=hubStatusContexts.get(t+':'+i),n=a.getStatus(),"),
        ("await jr(t,i,()=>e.getPlayerStatus(t,i));if(a.getPlaybackRevision()!==s",
         "await jr(t,i,()=>e.getPlayerStatus(t,i,{verify:hubVerify}));"
         "if(hubContext!==hubStatusContexts.get(r)||a.getPlaybackRevision()!==s"),
        ('let S=w.play_song_detail;typeof S.position==',
         'let S=w.play_song_detail;hubSongId=hubReportedSongId(S);typeof S.position=='),
        ("let w=JSON.parse(x);if(typeof w.volume",
         "let w=JSON.parse(x);if(hubPendingSeek(a))return;if(a.hubStream?.native&&(!a.streamStartedAtMs||a.hubStream.songId!==n.current_song?.id||"
         "!hubNativePositionMatches(a.hubStream,w.play_song_detail?.audio_id,w.play_song_detail?.position/1000)))return;"
         "if(typeof w.volume"),
        ("positionFromDevice:p>=0,streamDuration:f}", "positionFromDevice:p>=0,streamDuration:f,hubSongId}"),
    )
    # Preserve the upstream transport as the fallback. Only the verified L06A
    # path may mark the dispatched stream as absolute-positioned.
    transport_hooks = (
        ('observeTailLoop(e){let t=e.sampledAt??Date.now()', 'observeTailLoop(e){if(e.hubTailEnded)return true;let t=e.sampledAt??Date.now()'),
        ('s=-1,r=0,o=0,u=!1,l=n?.data?.info;', 's=-1,r=0,o=0,u=!1,hubAudioId,l=n?.data?.info;'),
        ('let c=JSON.parse(l);typeof c.status=="number"&&(s=c.status),c.play_song_detail',
         'let c=JSON.parse(l);hubAudioId=c.play_song_detail?.audio_id;typeof c.status=="number"&&(s=c.status),c.play_song_detail'),
        ('return{status:s,position:r,duration:o,hasPosition:u,...typeof n?.sampledAt',
         'return{status:s,position:r,duration:o,hasPosition:u,hubAudioId,...typeof n?.sampledAt'),
        ('{verify:e,tail:s}).finally(()=>{this.tailProbeQuery===r',
         '{verify:e,tail:s||!!(this.hubStream?.offset>0&&this.checkTimerDeadlineMs-Date.now()<=2500)})'
         '.then(sample=>hubNativeTailState(this,sample)).finally(()=>{this.tailProbeQuery===r'),
        ("let p=(await this.minaService.playURLs(this.targets,d,{title:s.title,artist:s.artist},n)).some(Boolean)",
         "let hubStream=hubStreamRequest(s,u,e?.hubRequestedSeek??o,this.targets);"
         "let p=(await this.minaService.playURLs(this.targets,d,{title:s.title,artist:s.artist,hubStream},n)).some(Boolean)"),
        ("this.pausedPositionSec=0,this.streamSeekOffsetSec=o,this.playbackSpeed=u;let y=f>0?o+f*u:o",
         "this.pausedPositionSec=0,this.hubStream=hubStream?.native?hubStream:null,"
         "this.streamSeekOffsetSec=this.hubStream?0:o,this.playbackSpeed=u;"
         "let y=f>0?this.streamSeekOffsetSec+f*u:(this.hubStream?this.hubStream.offset/1000:o)"),
        ("async replayCurrent(e=0,t){return t?.()===!1?!1:(t||this.endExternalPlayback(),"
         "this.playCurrent({seekSeconds:e,skipAnnouncement:!0,isCurrent:t}))}",
         "async replayCurrent(e=0,t,hubRequestedSeek){return t?.()===!1?!1:(t||this.endExternalPlayback(),"
         "this.playCurrent({seekSeconds:e,skipAnnouncement:!0,isCurrent:t,hubRequestedSeek}))}"),
        ('let d=Math.min(Math.floor(l),Math.max(0,g.duration-3)),h=c.getStatus().state==="paused";if(!await c.replayCurrent(d))',
         'let hubGoal=Math.min(Math.floor(l),Math.max(0,Math.ceil(g.duration)-1)),'
         'd=Math.min(Math.floor(l),Math.max(0,Math.ceil(g.duration-3)-1)),h=c.getStatus().state==="paused";'
         'if(h){let previous=hubPendingSeek(c);c.stopCheckTimer();hubRememberPausedSeek(c,hubGoal,previous);B(o,u,{state:"paused",position:hubGoal});'
         'await c.persistState();return m({success:true,seekPending:true,position:hubGoal,data:{state:"paused",position:hubGoal}})}'
         'if(!await c.replayCurrent(d,undefined,hubGoal))'),
        ('error:"failed to seek current song"});h&&await c.pause();', 'error:"failed to seek current song"});'
         'if(c.hubStream?.native)d=c.hubStream.offset/1000;'),
        ("{enabled:!!l.touchscreen_lyrics_enabled,metadata:g},o);return o()?{reserve:",
         "{enabled:!!l.touchscreen_lyrics_enabled,metadata:g},o);"
         "d=hubL06APlayback(r,t,i,u,l,n?.hubStream,o,am,d);return o()?{reserve:"),
        ('async playByMusicURL(e,t,i=!1,n,s="play-music",r){', 'async playByMusicURL(e,t,i=!1,n,s="play-music",r,hubStream){'),
        ('name:"xiaowei"}},stream:{url:t}}],list_params:', 'name:"xiaowei"}},stream:hubStream||{url:t}}],list_params:'),
    )
    pause_hooks = (
        ('if(this.hardStopped)return songloft.log.info(`[PlaylistManager] Resume after hard stop',
         'let hubPending=hubPendingSeek(this);if(hubPending)return hubResumePausedSeek(this,hubPending,e);'
         'if(this.hardStopped)return songloft.log.info(`[PlaylistManager] Resume after hard stop'),
        ('this.stopCheckTimer(e?.isCurrent),this.resetStreamEvidence(),this.confirmedTailStream=null',
         'this.stopCheckTimer(e?.isCurrent);this.hubSeekYielded=false;if(e?.hubResumePending&&e.hubResumePending===this.hubPausedSeek)'
         'this.hubPausedSeek.generation=this.getPlaybackRevision();else this.hubPausedSeek=null;'
         'this.resetStreamEvidence(),this.confirmedTailStream=null'),
        ('current_song:l.getCurrentSong()}});let g=await i.getConfig();',
         'current_song:l.getCurrentSong()}});if(hubPendingSeek(l)||l.hubSeekYielded)return m({success:false,error:"failed to resume at requested position"});'
         'let g=await i.getConfig();'),
        ('resume_seek_offset_sec:this.streamSeekOffsetSec}}async persistState',
         'resume_seek_offset_sec:this.streamSeekOffsetSec,hub_resume_seek_pending:!!hubPendingSeek(this)}}async persistState'),
        ('seekOffsetSec:s.resume_seek_offset_sec||0}}}catch', 'seekOffsetSec:s.resume_seek_offset_sec||0,'
         'hubSeekPending:s.hub_resume_seek_pending===true}}}catch'),
        ('this.state="paused",this.pausedPositionSec=e.positionSec,songloft.log.info(`[PlaylistManager] Restored paused state',
         'this.state="paused",this.pausedPositionSec=e.positionSec,e.hubSeekPending&&hubRememberPausedSeek(this,e.positionSec),'
         'songloft.log.info(`[PlaylistManager] Restored paused state'),
    )
    handoff_hooks = (
        ('deviceID:i.deviceID,name:i.name,miotDID:i.miotDID',
         'deviceID:i.deviceID,name:i.name,hubMac:hubRendererMac(i.mac),miotDID:i.miotDID'),
        ('device_id:r.deviceID,device_name:r.name,model:r.model',
         'device_id:r.deviceID,device_name:r.name,hub_renderer_mac:r.hubMac||o?.hub_renderer_mac||"",model:r.model'),
        ('a.post("/player/stop",', 'a.post("/player/release-to-dlna",async n=>{'
         'await hubReleaseToDlna(e,i,t,Le(n).mac,dt,Ka,Qa);return m({success:true})}),'
         'a.post("/player/renderer",async n=>{const {account_id,device_id}=Le(n);'
         'return m({success:true,data:await hubRendererForDevice(e,i,t,account_id,device_id)})}),'
         'a.post("/player/active-by-mac",async n=>{'
         'return m({success:true,data:await hubCloudActiveForMac(e,i,t,Le(n).mac)})}),'
         'a.post("/player/stop",'),
    )
    for original_hook, replacement in (*status_hooks, *transport_hooks, *pause_hooks, *handoff_hooks):
        if script.count(original_hook) != 1:
            raise ValueError("Pinned MIoT player source does not match: " + original_hook)
        script = script.replace(original_hook, replacement)
    members[manifest["main"]] = script.encode("utf-8")
    manifest["version"] = spec["hubVersion"]
    manifest["entryHash"] = hashlib.sha256(members[manifest["main"]]).hexdigest()
    # Songloft hashes sorted (path, content SHA-256) lines, excluding its own manifest.
    digest = hashlib.sha256()
    for name, content in sorted(members.items()):
        if name != "plugin.json" and not name.endswith("/"):
            digest.update(f"{name}\n{hashlib.sha256(content).hexdigest()}\n".encode("utf-8"))
    manifest["zipHash"] = digest.hexdigest()
    members["plugin.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as archive:
        for name, content in sorted(members.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o40755 if name.endswith("/") else 0o100644) << 16
            archive.writestr(info, content)


def stage_songloft(runtime: Path, asset_dir: Path | None = None):
    assets = json.loads(LOCK.read_text(encoding="utf-8"))["releaseAssets"]
    engine, plugin = assets["songloft"], assets["songloftMiot"]
    binary = runtime / "bin/songloft"
    binary.parent.mkdir(parents=True, exist_ok=True)
    package = runtime / "miot.jsplugin.zip"
    if asset_dir is None:
        with tempfile.TemporaryDirectory(prefix="hub-songloft-") as scratch:
            _build_engine(engine, binary, Path(scratch))
            original = Path(scratch) / "upstream-miot.zip"
            _download(plugin["distribution"], plugin["sha256"], original)
            _adapt_miot(plugin, original, package)
    else:
        shutil.copyfile(asset_dir / "songloft-hub-arm64", binary)
        _adapt_miot(plugin, asset_dir / "miot.jsplugin.zip", package)
    _verify(binary, engine["sha256"])
    _verify(package, plugin["hubSha256"])
    binary.chmod(0o755)
    licenses = runtime / "licenses"
    shutil.copytree(ROOT / "adapters/songloft/licenses", licenses, dirs_exist_ok=True)
    rebuild = licenses / "rebuild"
    rebuild.mkdir(parents=True, exist_ok=True)
    plugin_patches = [ROOT / name for name in (plugin["patch"], *plugin.get("additionalPatches", []))]
    for source in (LOCK, *engine_patches(engine), *plugin_patches, Path(__file__)):
        shutil.copyfile(source, rebuild / source.name)
