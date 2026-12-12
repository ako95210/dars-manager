import { useEffect, useRef, useState } from "react";
import { api, AudioAdjustmentSettings, AudioInspection, Job } from "./api";

const terminal = new Set<Job["state"]>(["completed", "failed", "cancelled", "expired"]);
const MAX_RANGES = 200;
const BREATH = 0.15;
type Range = [number, number];
type RangeDraft = { id: string; start: string; end: string };

type Props = {
  active: boolean;
  sourceJobId: string;
  projectId: string;
  audio: Job;
  versions: Job[];
  selectedAdjustment: Job | null;
  archiveJob: Job | null;
  archiving: boolean;
  archiveBusy: boolean;
  onArchive: () => void;
  beforeCreate: () => Promise<string | null>;
  onCreated: (job: Job) => void;
  onUpdated: (job: Job) => void;
  onSelect: (job: Job | null) => void;
  onBack: () => void;
  onContinue: () => void;
};

function stamp(seconds: number) {
  const value = Math.max(0, Math.round(seconds * 1000));
  const minutes = Math.floor(value / 60000);
  return `${String(minutes).padStart(2, "0")}:${((value % 60000) / 1000).toFixed(3).padStart(6, "0")}`;
}

function seconds(value: string) {
  const normalized = value.trim().replace(",", ".");
  if (!normalized) return NaN;
  const parts = normalized.split(":");
  if (parts.length > 3 || parts.some((part) => !/^\d+(?:\.\d+)?$/.test(part))) return NaN;
  const numbers = parts.map(Number);
  if (numbers.slice(1).some((part) => part >= 60)) return NaN;
  return numbers.reduce((total, part) => total * 60 + part, 0);
}

function draft(range: Range): RangeDraft {
  return { id: crypto.randomUUID(), start: stamp(range[0]), end: stamp(range[1]) };
}

function subtract(ranges: Range[], cuts: Range[]): Range[] {
  return cuts.reduce((remaining, [cutStart, cutEnd]) => remaining.flatMap(([start, end]): Range[] => {
    if (cutEnd <= start || cutStart >= end) return [[start, end]];
    const next: Range[] = [];
    if (cutStart - start >= 0.02) next.push([start, Math.min(end, cutStart)]);
    if (end - cutEnd >= 0.02) next.push([Math.max(start, cutEnd), end]);
    return next;
  }), ranges);
}

function message(reason: unknown, fallback: string) {
  return reason instanceof Error ? reason.message : fallback;
}

export function AudioAdjustmentLab({ active, sourceJobId, projectId, audio, versions, selectedAdjustment, archiveJob, archiving, archiveBusy, onArchive, beforeCreate, onCreated, onUpdated, onSelect, onBack, onContinue }: Props) {
  const sourceDuration = audio.metrics.duration_seconds || 0;
  const [duration, setDuration] = useState(sourceDuration);
  const [title, setTitle] = useState(`${audio.content?.title || "Extrait audio"} — ajusté`.slice(0, 180));
  const [ranges, setRanges] = useState<RangeDraft[]>(() => sourceDuration > 0 ? [draft([0, sourceDuration])] : []);
  const [undoRanges, setUndoRanges] = useState<RangeDraft[] | null>(null);
  const [cutStart, setCutStart] = useState("00:00.000");
  const [cutEnd, setCutEnd] = useState("00:00.000");
  const [gain, setGain] = useState(0);
  const [normalize, setNormalize] = useState(false);
  const [fadeIn, setFadeIn] = useState("0");
  const [fadeOut, setFadeOut] = useState("0");
  const [threshold, setThreshold] = useState("-40");
  const [minSilence, setMinSilence] = useState("0.6");
  const [inspectionJob, setInspectionJob] = useState<Job | null>(null);
  const [inspection, setInspection] = useState<AudioInspection | null>(null);
  const [inspectionStarting, setInspectionStarting] = useState(false);
  const [selectedSilences, setSelectedSilences] = useState<number[]>([]);
  const [voiceAssetId, setVoiceAssetId] = useState<string | null>(null);
  const [voiceName, setVoiceName] = useState("");
  const [voiceUrl, setVoiceUrl] = useState("");
  const [voiceDuration, setVoiceDuration] = useState(0);
  const [voicePosition, setVoicePosition] = useState<"intro" | "outro">("intro");
  const [voiceText, setVoiceText] = useState("");
  const [uploading, setUploading] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);
  const stopTimer = useRef<number | null>(null);
  const mounted = useRef(true);
  const inspectionLoaded = useRef<string | null>(null);
  const inspectionBusy = Boolean(inspectionJob && !terminal.has(inspectionJob.state));
  const generationBusy = versions.some((version) => !terminal.has(version.state));

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (stopTimer.current !== null) window.clearTimeout(stopTimer.current);
    };
  }, []);
  useEffect(() => {
    if (!active) {
      panelRef.current?.querySelectorAll("audio").forEach((player) => player.pause());
      if (stopTimer.current !== null) window.clearTimeout(stopTimer.current);
    }
  }, [active]);
  useEffect(() => () => { if (voiceUrl.startsWith("blob:")) URL.revokeObjectURL(voiceUrl); }, [voiceUrl]);

  useEffect(() => {
    if (!inspectionJob || terminal.has(inspectionJob.state)) return;
    let live = true;
    const timer = window.setInterval(() => {
      api.job(inspectionJob.id).then((updated) => { if (live) setInspectionJob(updated); })
        .catch((reason) => { if (live) setError(message(reason, "Le suivi de l’analyse est indisponible.")); });
    }, 1200);
    return () => { live = false; window.clearInterval(timer); };
  }, [inspectionJob?.id, inspectionJob?.state]);

  useEffect(() => {
    if (inspectionJob?.state !== "completed" || inspectionLoaded.current === inspectionJob.id) return;
    let live = true;
    api.audioInspection(inspectionJob.id).then((result) => {
      if (!live) return;
      inspectionLoaded.current = inspectionJob.id;
      setInspection(result);
      const candidates = result.silences.flatMap(([start, end], index) => end - start > 2 * BREATH + 0.02 ? [index] : []);
      setSelectedSilences(candidates.slice(0, MAX_RANGES - 1));
      setNotice(candidates.length
        ? `${candidates.length} silence(s) repéré(s). Choisissez les coupes à appliquer ; 0,15 s de respiration sera conservée de chaque côté.${candidates.length >= MAX_RANGES ? " Les 199 premiers sont présélectionnés pour respecter la limite du montage." : ""}${result.silences_truncated ? " L’analyse contient les 2 000 premiers silences ; augmentez la durée minimum pour cibler les pauses les plus longues." : ""}`
        : "Aucun silence assez long n’a été repéré avec ces réglages.");
    }).catch((reason) => { if (live) setError(message(reason, "Impossible de récupérer l’analyse audio.")); });
    return () => { live = false; };
  }, [inspectionJob?.id, inspectionJob?.state]);

  const parsedRanges: Range[] = ranges.map((range) => [seconds(range.start), seconds(range.end)]);
  let previousEnd = 0;
  const validRanges = ranges.length > 0 && ranges.length <= MAX_RANGES && duration > 0 && parsedRanges.every(([start, end]) => {
    const valid = Number.isFinite(start) && Number.isFinite(end) && start >= previousEnd && start >= 0 && end - start >= 0.0199 && end <= duration + 0.001;
    previousEnd = end;
    return valid;
  });
  const retainedDuration = validRanges ? parsedRanges.reduce((total, [start, end]) => total + end - start, 0) : 0;
  const numericFadeIn = Number(fadeIn.replace(",", "."));
  const numericFadeOut = Number(fadeOut.replace(",", "."));
  const validFades = fadeIn.trim() !== "" && fadeOut.trim() !== "" && [numericFadeIn, numericFadeOut].every((value) => Number.isFinite(value) && value >= 0 && value <= 5 && value <= retainedDuration) && numericFadeIn + numericFadeOut <= retainedDuration;
  const canCreate = validRanges && validFades && title.trim() && !creating && !uploading && !generationBusy;
  const waveform = inspection?.waveform || [];
  const selectedTitle = selectedAdjustment?.content?.title || audio.content?.title || "Audio original";
  const matchingArchive = selectedAdjustment && archiveJob?.state === "completed"
    && archiveJob.artifacts.includes("archive")
    && archiveJob.content?.audio_adjustment_job_id === selectedAdjustment.id;

  function applyRanges(next: Range[]) {
    if (next.length === 0) { setError("Conservez au moins un passage de l’audio."); return; }
    if (next.length > MAX_RANGES) { setError("Le montage est limité à 200 passages. Appliquez moins de coupes ou retirez certaines propositions."); return; }
    setUndoRanges(ranges);
    setRanges(next.map(draft));
    setError("");
  }

  function removePassage() {
    const start = seconds(cutStart), end = seconds(cutEnd);
    if (!validRanges || !Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start || end > duration + 0.001) {
      setError("Indiquez un début et une fin valides à l’intérieur de l’audio."); return;
    }
    applyRanges(subtract(parsedRanges, [[start, end]]));
  }

  function listen(start: number, end?: number) {
    const player = audioRef.current;
    if (!player || !Number.isFinite(start)) return;
    if (stopTimer.current !== null) window.clearTimeout(stopTimer.current);
    player.currentTime = Math.max(0, start);
    void player.play().catch(() => setError("La lecture audio n’a pas pu démarrer."));
    if (end !== undefined) stopTimer.current = window.setTimeout(() => player.pause(), Math.max(100, (end - start) * 1000));
  }

  async function inspect() {
    const thresholdValue = Number(threshold.replace(",", "."));
    const silenceValue = Number(minSilence.replace(",", "."));
    if (!Number.isFinite(thresholdValue) || thresholdValue < -60 || thresholdValue > -20 || !Number.isFinite(silenceValue) || silenceValue < 0.3 || silenceValue > 5) {
      setError("Choisissez un seuil entre −60 et −20 dB et une durée de silence entre 0,3 et 5 secondes."); return;
    }
    setInspectionStarting(true); setError("");
    try {
      const created = await api.inspectAudioAdjustment(sourceJobId, audio.id, thresholdValue, silenceValue);
      if (mounted.current) setInspectionJob(created);
    } catch (reason) { if (mounted.current) setError(message(reason, "L’analyse audio n’a pas pu démarrer.")); }
    finally { if (mounted.current) setInspectionStarting(false); }
  }

  async function importVoice(file: File) {
    if (!/\.(aac|flac|m4a|mp3|mpeg|mpga|ogg|opus|wav)$/i.test(file.name)) {
      setError("Choisissez un fichier MP3, WAV, M4A, OGG, FLAC, AAC, OPUS, MPEG ou MPGA."); return;
    }
    if (!file.size) { setError("Ce fichier est vide."); return; }
    setUploading(true); setError("");
    try {
      const asset = await api.uploadAudioComplement(projectId, file);
      if (!mounted.current) return;
      setVoiceAssetId(asset.id); setVoiceName(file.name); setVoiceDuration(0); setVoiceUrl(URL.createObjectURL(file));
      setNotice("Complément vocal importé. Choisissez son placement et ajoutez son texte si vous souhaitez le sous-titrer.");
    } catch (reason) { if (mounted.current) setError(message(reason, "L’import du complément vocal a échoué.")); }
    finally { if (mounted.current) setUploading(false); }
  }

  async function create() {
    if (!canCreate) return;
    setCreating(true); setError(""); setNotice("");
    try {
      const checksum = await beforeCreate();
      if (!checksum || !mounted.current) return;
      const settings: AudioAdjustmentSettings = {
        keep_ranges: parsedRanges.map(([start, end]) => [start, Math.min(end, duration)]),
        gain_db: gain, normalize, fade_in_seconds: numericFadeIn, fade_out_seconds: numericFadeOut,
        voice_asset_id: voiceAssetId, voice_position: voicePosition, voice_text: voiceAssetId ? voiceText.trim() : "",
      };
      const created = await api.createAudioAdjustment(sourceJobId, checksum, audio.id, title.trim(), settings);
      if (!mounted.current) return;
      onCreated(created);
      setNotice("Votre nouvelle version est en préparation. Écoutez-la, puis choisissez « Utiliser cette version ».");
    } catch (reason) { if (mounted.current) setError(message(reason, "La création de l’audio ajusté a échoué.")); }
    finally { if (mounted.current) setCreating(false); }
  }

  function restoreSettings(version: Job) {
    const settings = version.content?.settings;
    if (!settings) return;
    setTitle(version.content?.title || title);
    applyRanges(settings.keep_ranges);
    setGain(settings.gain_db); setNormalize(settings.normalize);
    setFadeIn(String(settings.fade_in_seconds)); setFadeOut(String(settings.fade_out_seconds));
    setVoiceAssetId(settings.voice_asset_id || null); setVoicePosition(settings.voice_position || "intro"); setVoiceText(settings.voice_text || "");
    setVoiceName(settings.voice_asset_id ? "Complément enregistré" : "");
    setVoiceUrl(settings.voice_asset_id && version.artifacts.includes("voice_audio") ? api.artifactUrl(version.id, "voice_audio") : "");
    setVoiceDuration(0);
    setNotice("Les réglages de cette version sont chargés. Leur modification créera une nouvelle version.");
  }

  async function cancel(version: Job, inspectionOnly = false) {
    try {
      const updated = await api.cancelJob(version.id);
      if (!mounted.current) return;
      if (inspectionOnly) setInspectionJob(updated); else onUpdated(updated);
    } catch (reason) { if (mounted.current) setError(message(reason, "L’annulation n’a pas pu être demandée.")); }
  }

  return (
    <section className="studio-lab-panel audio-adjustment-lab" role="tabpanel" aria-label="Ajustement Audio" ref={panelRef} onPlayCapture={(event) => { const current = event.target; if (current instanceof HTMLAudioElement) panelRef.current?.querySelectorAll("audio").forEach((player) => { if (player !== current) player.pause(); }); }}>
      <header className="editor-heading"><div><span className="eyebrow">Ajustement Audio · optionnel</span><h2>Préparer une version à votre rythme</h2><p>Coupez un passage, ajustez le son ou ajoutez une introduction. Chaque résultat est enregistré séparément.</p></div><span className="audio-lab-original-badge">Original conservé</span></header>
      <div className="adjustment-source"><div><span>Audio original de cet extrait</span><strong>{audio.content?.title || "Extrait audio"}</strong><small>{stamp(duration)} · repères utilisés pour les coupes</small></div><audio controls preload="metadata" ref={audioRef} src={api.artifactUrl(audio.id, "selection_audio")} onLoadedMetadata={(event) => { const actual = event.currentTarget.duration; if (Number.isFinite(actual) && actual > 0 && duration <= 0) { setDuration(actual); setRanges([draft([0, actual])]); } }} /></div>
      {error && <p className="form-error" role="alert">{error}</p>}
      {notice && <p className="audio-lab-notice" role="status">{notice}</p>}
      <section className="audio-lab-card">
        <header><div><span className="eyebrow">01 · Durée et silences</span><h3>Conserver les passages utiles</h3></div><div className="audio-lab-duration"><strong>{stamp(retainedDuration)}</strong><span>conservé sur {stamp(duration)}</span></div></header>
        {waveform.length > 0 && <div className="audio-lab-wave"><svg aria-label="Forme d’onde de l’audio original ; les zones vertes sont conservées" role="img" viewBox="0 0 1000 88" preserveAspectRatio="none" onClick={(event) => { const rect = event.currentTarget.getBoundingClientRect(); listen((event.clientX - rect.left) / rect.width * duration); }}>
          {waveform.map((value, index) => <rect key={index} x={index * 1000 / waveform.length} y={44 - Math.max(1, Math.min(1, Math.abs(value)) * 39)} width={Math.max(0.5, 1000 / waveform.length - 1)} height={Math.max(2, Math.min(1, Math.abs(value)) * 78)} fill="#607a8d" />)}
          {validRanges && parsedRanges.map(([start, end], index) => <rect key={index} x={start / duration * 1000} width={(end - start) / duration * 1000} y={0} height={88} fill="#1fbc88" opacity=".18" />)}
        </svg><small>Cliquez pour écouter l’original à cet endroit. Les plages vertes seront conservées.</small></div>}
        <div className="audio-lab-cut-form">
          <label>Début du passage à retirer<input aria-label="Début de la coupe" value={cutStart} onChange={(event) => setCutStart(event.target.value)} placeholder="00:12.500" inputMode="decimal" /><button type="button" onClick={() => setCutStart(stamp(audioRef.current?.currentTime || 0))}>Prendre la position de lecture</button></label>
          <label>Fin du passage à retirer<input aria-label="Fin de la coupe" value={cutEnd} onChange={(event) => setCutEnd(event.target.value)} placeholder="00:15.000" inputMode="decimal" /><button type="button" onClick={() => setCutEnd(stamp(audioRef.current?.currentTime || 0))}>Prendre la position de lecture</button></label>
          <button className="button secondary" type="button" disabled={!validRanges} onClick={removePassage}>Retirer ce passage</button>
        </div>
        <details className="audio-lab-ranges"><summary>{ranges.length} passage(s) conservé(s) · modifier les repères</summary><p>Repères de l’original, au format minutes:secondes ou en secondes. Les passages restent dans leur ordre initial.</p>
          {ranges.map((range, index) => <div className="audio-lab-range" key={range.id}><span>{String(index + 1).padStart(2, "0")}</span><label>Début<input aria-label={`Début du passage ${index + 1}`} value={range.start} onChange={(event) => { setUndoRanges(ranges); setRanges(ranges.map((item) => item.id === range.id ? { ...item, start: event.target.value } : item)); }} /></label><label>Fin<input aria-label={`Fin du passage ${index + 1}`} value={range.end} onChange={(event) => { setUndoRanges(ranges); setRanges(ranges.map((item) => item.id === range.id ? { ...item, end: event.target.value } : item)); }} /></label><button className="button secondary compact" disabled={!validRanges} onClick={() => listen(seconds(range.start), seconds(range.end))} type="button" aria-label={`Écouter le passage ${index + 1}`}>Écouter</button><button className="audio-lab-remove" disabled={ranges.length === 1} onClick={() => { setUndoRanges(ranges); setRanges(ranges.filter((item) => item.id !== range.id)); }} type="button" aria-label={`Retirer le passage ${index + 1}`}>×</button></div>)}
        </details>
        {!validRanges && <p className="form-error">Chaque passage doit durer au moins 0,02 seconde, rester dans l’audio et ne pas chevaucher le précédent.</p>}
        <div className="audio-lab-range-actions"><button className="button secondary compact" type="button" disabled={!undoRanges} onClick={() => { if (undoRanges) { setRanges(undoRanges); setUndoRanges(null); setError(""); } }}>Annuler la dernière coupe</button><button className="button secondary compact" type="button" onClick={() => applyRanges([[0, duration]])}>Tout conserver</button></div>
        <div className="audio-lab-silences"><div><h4>Repérer les silences</h4><p>La détection propose des coupes. Vous gardez la main avant de modifier le montage.</p></div><div className="audio-lab-inspection-fields"><label>Silence minimum (s)<input type="number" min="0.3" max="5" step="0.1" value={minSilence} onChange={(event) => setMinSilence(event.target.value)} /></label><label>Seuil de silence (dB)<input type="number" min="-60" max="-20" step="1" value={threshold} onChange={(event) => setThreshold(event.target.value)} /></label><button className="button secondary" type="button" onClick={() => void inspect()} disabled={inspectionStarting || inspectionBusy}>{inspectionBusy ? "Analyse en cours…" : inspectionStarting ? "Préparation…" : "Détecter les silences"}</button></div>
          {inspectionJob && inspectionJob.state !== "completed" && <div className="audio-lab-job" role="status"><span>{inspectionJob.error || inspectionJob.message}</span>{inspectionBusy && <><progress max={1} value={inspectionJob.progress} /><button className="button secondary compact" type="button" onClick={() => void cancel(inspectionJob, true)} disabled={inspectionJob.state === "cancelling"}>Annuler l’analyse</button></>}</div>}
          {inspection && inspection.silences.length > 0 && <><div className="audio-lab-silence-list">{inspection.silences.map(([start, end], index) => end - start > 2 * BREATH + 0.02 && <label key={`${start}-${end}`}><input type="checkbox" checked={selectedSilences.includes(index)} onChange={(event) => setSelectedSilences((current) => event.target.checked ? [...current, index] : current.filter((item) => item !== index))} /><span>{stamp(start)} → {stamp(end)}</span><small>{(end - start - 2 * BREATH).toFixed(2)} s à retirer</small><button type="button" onClick={() => listen(Math.max(0, start - .3), Math.min(duration, end + .3))} aria-label={`Écouter le silence à ${stamp(start)}`}>Écouter</button></label>)}</div><div className="audio-lab-silence-actions"><span>0,15 s de respiration conservée de chaque côté</span><button className="button secondary compact" type="button" disabled={!validRanges || !selectedSilences.length} onClick={() => { applyRanges(subtract(parsedRanges, selectedSilences.map((index) => [inspection.silences[index][0] + BREATH, inspection.silences[index][1] - BREATH]))); }}>Appliquer {selectedSilences.length} coupe(s)</button></div></>}
        </div>
      </section>
      <div className="audio-lab-settings-grid">
        <section className="audio-lab-card"><header><div><span className="eyebrow">02 · Volume et transitions</span><h3>Régler le niveau et les fondus</h3></div></header><label className="audio-lab-gain">Volume de l’extrait <output>{gain > 0 ? "+" : ""}{gain} dB</output><input type="range" min="-24" max="12" step="1" value={gain} onChange={(event) => setGain(Number(event.target.value))} /></label><label className="audio-lab-checkbox"><input type="checkbox" checked={normalize} onChange={(event) => setNormalize(event.target.checked)} /><span>Ajuster automatiquement le volume<small>Le niveau est limité pour éviter la saturation.</small></span></label><div className="audio-lab-fades"><label>Fondu d’entrée (s)<input type="number" min="0" max="5" step="0.1" value={fadeIn} onChange={(event) => setFadeIn(event.target.value)} /></label><label>Fondu de sortie (s)<input type="number" min="0" max="5" step="0.1" value={fadeOut} onChange={(event) => setFadeOut(event.target.value)} /></label></div>{!validFades && <p className="form-error">Chaque fondu doit durer de 0 à 5 secondes, et leur somme ne doit pas dépasser la durée conservée.</p>}</section>
        <section className="audio-lab-card"><header><div><span className="eyebrow">03 · Complément vocal</span><h3>Ajouter une introduction ou une conclusion</h3></div></header><p>Importez un enregistrement vocal. Il sera placé avant ou après votre extrait.</p><label className="button secondary audio-lab-upload">{uploading ? "Import en cours…" : voiceAssetId ? "Remplacer le complément vocal" : "Importer un fichier audio"}<input type="file" accept=".mp3,.wav,.m4a,.ogg,.flac,.aac,.opus,.mpeg,.mpga" disabled={uploading} onChange={(event) => { const file = event.target.files?.[0]; event.target.value = ""; if (file) void importVoice(file); }} /></label>{voiceAssetId && <div className="audio-lab-voice"><div><strong>{voiceName || "Complément enregistré"}</strong><button className="audio-lab-remove" type="button" aria-label="Retirer le complément vocal" onClick={() => { setVoiceAssetId(null); setVoiceName(""); setVoiceUrl(""); setVoiceDuration(0); setVoiceText(""); }}>×</button></div>{voiceUrl && <audio controls preload="metadata" src={voiceUrl} onLoadedMetadata={(event) => { const value = event.currentTarget.duration; if (Number.isFinite(value)) setVoiceDuration(value); }} />}<label>Placement<select value={voicePosition} onChange={(event) => setVoicePosition(event.target.value as "intro" | "outro")}><option value="intro">Avant l’extrait · introduction</option><option value="outro">Après l’extrait · conclusion</option></select></label><label>Texte de la voix · facultatif<textarea rows={3} maxLength={2000} value={voiceText} onChange={(event) => setVoiceText(event.target.value)} placeholder="Saisissez les paroles pour les afficher dans les sous-titres de la vidéo." /><small>2 000 caractères maximum. Ce texte accompagne la voix ajoutée ; vos sous-titres corrigés restent conservés.</small></label></div>}</section>
      </div>
      <section className="audio-lab-save"><label>Nom de cette version<input maxLength={180} value={title} onChange={(event) => setTitle(event.target.value)} placeholder="Extrait ajusté" /></label><div><strong>{stamp(retainedDuration + voiceDuration)}</strong><small>{voiceAssetId && !voiceDuration ? "durée conservée, avant ajout de la voix" : "durée estimée du résultat"}</small></div><button className="button accent" type="button" disabled={!canCreate} onClick={() => void create()}>{creating ? "Préparation…" : generationBusy ? "Création en cours…" : "Créer une nouvelle version"}</button></section>
      <section className="audio-lab-card audio-lab-versions"><header><div><span className="eyebrow">Écouter et choisir</span><h3>Version utilisée pour la vidéo</h3></div><button className={`button ${selectedAdjustment ? "secondary" : "accent"} compact`} type="button" onClick={() => onSelect(null)}>{selectedAdjustment ? "Revenir à l’original" : "✓ Original sélectionné"}</button></header><p>Écoutez le résultat avant de le sélectionner. Les sous-titres corrigés suivent automatiquement les coupes dans la vidéo.</p>{versions.length === 0 && <p className="audio-lab-empty">Vos versions ajustées apparaîtront ici après leur création.</p>}{versions.map((version) => <article className={selectedAdjustment?.id === version.id ? "selected" : ""} key={version.id}><div className="audio-lab-version-heading"><strong>{version.content?.title || "Version ajustée"}</strong><small>{version.state === "completed" ? `${stamp(version.metrics.duration_seconds || 0)}${selectedAdjustment?.id === version.id ? " · sélectionnée" : ""}` : version.error || version.message}</small></div>{version.state === "completed" && version.artifacts.includes("selection_audio") ? <><audio controls preload="metadata" src={api.artifactUrl(version.id, "selection_audio")} /><div className="audio-lab-version-actions">{version.metrics.peak_limited && <small className="audio-lab-peak-note">Le volume a été limité pour éviter la saturation.</small>}<button className={`button ${selectedAdjustment?.id === version.id ? "secondary" : "accent"} compact`} type="button" onClick={() => onSelect(version)} disabled={selectedAdjustment?.id === version.id}>{selectedAdjustment?.id === version.id ? "✓ Version sélectionnée" : "Utiliser cette version"}</button><a className="button secondary compact" download href={api.artifactUrl(version.id, "selection_audio")}>Télécharger</a>{version.content?.settings && <button className="audio-lab-link" type="button" onClick={() => restoreSettings(version)}>Reprendre les réglages</button>}</div></> : !terminal.has(version.state) ? <div className="audio-lab-job"><progress max={1} value={version.progress} /><span>{Math.round(version.progress * 100)} %</span><button className="button secondary compact" type="button" disabled={version.state === "cancelling"} onClick={() => void cancel(version)}>Annuler</button></div> : <p className="form-error">{version.error || "Cette version n’est pas disponible. Vous pouvez relancer sa création."}</p>}</article>)}</section>
      {selectedAdjustment && <section className="audio-lab-card audio-lab-archive"><div><span className="eyebrow">Sauvegarde du projet</span><h3>Conserver ce montage sur votre ordinateur</h3><p>Le fichier .dars conserve le cours, vos sous-titres corrigés et la version audio sélectionnée. Vous pouvez le créer avant la vidéo.</p></div><div className="audio-lab-archive-actions">{matchingArchive && archiveJob ? <a className="button accent" download href={api.artifactUrl(archiveJob.id, "archive")}>Télécharger le montage (.dars)</a> : <button className="button secondary" type="button" disabled={archiving || archiveBusy} onClick={onArchive}>{archiving ? "Préparation de la sauvegarde…" : archiveBusy ? "Archivage en cours…" : "Sauvegarder ce montage (.dars)"}</button>}{archiveBusy && archiveJob && <div className="audio-lab-job" role="status"><progress max={1} value={archiveJob.progress} /><span>{Math.round(archiveJob.progress * 100)} % · {archiveJob.message}</span></div>}{archiveJob?.state === "failed" && archiveJob.content?.audio_adjustment_job_id === selectedAdjustment.id && <p className="form-error" role="alert">{archiveJob.error || "La sauvegarde n’a pas abouti. Vous pouvez la relancer."}</p>}</div></section>}
      <div className="audio-lab-current" role="status"><span>Pour la prochaine vidéo</span><strong>{selectedTitle}{!selectedAdjustment ? " · original" : ""}</strong></div>
      <div className="lab-next-actions"><button className="button secondary" type="button" onClick={onBack}>Retour aux sous-titres</button><button className="button accent" type="button" onClick={onContinue}>Continuer vers Création Vidéo</button></div>
    </section>
  );
}
