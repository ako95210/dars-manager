import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import { studioApi, type StudioAudioSettings, type StudioBatch, type StudioCapabilities, type StudioClip, type StudioCue, type StudioOptions, type StudioQuote, type StudioReview, type StudioRow, type StudioState, type StudioTool } from "./studioApi";
import "./studio.css";

const toolInfo: { id: StudioTool; icon: string; title: string; description: string; detail: string }[] = [
  { id: "montage", icon: "▧", title: "Montage vidéo", description: "Associez vos audios à une image ou un fond animé et créez vos vidéos en une fois.", detail: "Sans transcription imposée" },
  { id: "transcription", icon: "≋", title: "Transcription", description: "Retrouvez le texte d’un audio ou d’une vidéo déjà montée, puis téléchargez-le.", detail: "Texte et fichiers de sous-titres" },
  { id: "subtitles", icon: "▤", title: "Sous-titres", description: "Synchronisez votre texte ou faites-le transcrire, puis relisez et corrigez les sous-titres.", detail: "Correction IA facultative" },
  { id: "clips", icon: "✂", title: "Extraits audio", description: "Préparez des extraits de moins de trois minutes, avec leurs titres et des retouches au besoin.", detail: "Découpage et laboratoire audio" },
];
const stateLabels: Record<StudioState, string> = { draft: "À préparer", queued: "En attente", running: "En cours", action_required: "Action requise", completed: "Terminé", failed: "Échec", cancelled: "Annulé", expired: "Médias expirés" };
const stepLabels: Record<string, string> = { prepare: "Préparation", transcribe: "Transcription", align: "Synchronisation", proofread: "Correction IA", audio_review: "Retouche audio", review_audio: "Revue audio", review_subtitles: "Revue des sous-titres", clips_export: "Export des extraits", audio_edit: "Ajustement audio", subtitles_review: "Revue des sous-titres", subtitle_review: "Revue des sous-titres", clips_review: "Revue des extraits", shorts: "Extraits courts", clip: "Extraits courts", clips: "Extraits courts", render: "Rendu vidéo", export: "Exports", export_clips: "Export des extraits", montage: "Montage", subtitles: "Sous-titres", finalize: "Finalisation" };
const sourceAccept = ".mp3,.wav,.m4a,.aac,.ogg,.opus,.flac,.mpeg,.mp4,.mov,.webm";
const editable = (row: StudioRow) => row.state === "draft";
const money = (value: string, currency = "USD") => new Intl.NumberFormat("fr", { style: "currency", currency, minimumFractionDigits: Number(value) > 0 && Number(value) < .01 ? 4 : 2, maximumFractionDigits: 4 }).format(Number(value) || 0);
const date = (value: string) => value && Number.isFinite(Date.parse(value)) ? new Intl.DateTimeFormat("fr", { dateStyle: "short", timeStyle: "short" }).format(new Date(value)) : "—";
const duration = (seconds: number) => `${Math.floor((seconds || 0) / 60)} min ${Math.floor((seconds || 0) % 60).toString().padStart(2, "0")} s`;
const bytes = (size: number) => size >= 1e9 ? `${(size / 1e9).toFixed(1)} Go` : `${(size / 1e6).toFixed(1)} Mo`;
const errorMessage = (reason: unknown) => reason instanceof Error ? reason.message : "La demande n’a pas pu aboutir.";
const stem = (name: string) => name.replace(/\.[^.]+$/, "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").trim().toLowerCase();
const titleFrom = (name: string) => name.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").slice(0, 180);

function preset(tool: StudioTool): StudioOptions {
  return { montage: tool === "montage", transcribe: tool !== "montage", subtitles: tool === "subtitles", shorts: tool === "clips", audio_review: tool === "clips", subtitle_review: true, ai_correction: false, transcription_mode: "local", shorts_mode: "local", language: "fr", format: "16:9", title: "" };
}

export function StudioTools({ compact = false }: { compact?: boolean }) {
  return <section className="studio-tools" aria-label="Outils de création">
    <header><div><span className="eyebrow">Votre atelier V3</span><h2>Choisissez ce que vous voulez créer</h2></div>{compact && <a className="studio-link-button" href="#tools">Voir les outils et mes lots</a>}</header>
    <div className="studio-tool-grid">{toolInfo.map((tool) => <a className="studio-tool" href={`#studio/${tool.id}`} key={tool.id}><span className="studio-tool-icon" aria-hidden="true">{tool.icon}</span><strong>{tool.title}</strong><p>{tool.description}</p><small>{tool.detail}</small></a>)}</div>
    <div className="studio-batch-entry"><div><strong>Plusieurs projets à préparer ?</strong><p>Déposez vos médias, choisissez les opérations par projet et lancez votre sélection.</p></div><a className="button accent" href="#studio">Préparer un lot</a></div>
  </section>;
}

function Help() {
  return <details className="studio-help"><summary>Comment utiliser l’atelier V3</summary><ol>
    <li>Choisissez un outil ou préparez un lot. Chaque audio ou vidéo source devient un projet.</li>
    <li>Associez le fond et, si vous en avez une, la transcription. Ajustez les opérations de chaque projet.</li>
    <li>Sélectionnez les projets à lancer, consultez le devis puis confirmez. Vous pouvez ensuite fermer la page.</li>
    <li>Revenez dans « Mes lots ». Les étapes automatiques s’enchaînent ; une retouche choisie apparaît en « Action requise ».</li>
    <li>Relisez les sous-titres, vérifiez les extraits et téléchargez vos résultats avant leur expiration. L’archive .dars conserve aussi les médias et réglages du lot.</li>
  </ol><a href="/tutoriel/" target="_blank" rel="noopener noreferrer">Revoir le tutoriel du parcours de cours existant</a></details>;
}

function OptionFields({ options, onChange, capabilities, hasTranscript, hasVideo = false }: { options: StudioOptions; onChange: (value: StudioOptions) => void; capabilities: StudioCapabilities | null; hasTranscript: boolean; hasVideo?: boolean }) {
  const change = <K extends keyof StudioOptions>(key: K, value: StudioOptions[K]) => {
    const next = { ...options, [key]: value };
    if (key === "subtitles" && !value) next.ai_correction = false;
    if (key === "shorts" && value && !hasTranscript) next.transcribe = true;
    if (key === "subtitles" && value && !hasTranscript) next.transcribe = true;
    onChange(next);
  };
  return <>
    <div className="studio-form-grid">
      <label>Langue<select value={options.language} onChange={(event) => change("language", event.target.value)}>{(capabilities?.languages || ["fr", "ar", "en"]).map((language) => <option key={language} value={language}>{({ fr: "Français", ar: "Arabe", en: "Anglais", auto: "Détection automatique" } as Record<string, string>)[language] || language}</option>)}</select></label>
      <label>Format vidéo<select value={options.format} onChange={(event) => change("format", event.target.value)}>{(capabilities?.formats || ["16:9", "9:16", "1:1"]).map((format) => <option key={format} value={format}>{format}{format === "16:9" ? " — paysage" : format === "9:16" ? " — vertical" : format === "1:1" ? " — carré" : ""}</option>)}</select><span className="studio-field-hint">Pour le montage sur un fond. Une vidéo importée garde son format.</span></label>
    </div>
    <div className="studio-option-grid">
      <label className="studio-check"><input type="checkbox" checked={options.montage} disabled={hasVideo} onChange={(event) => change("montage", event.target.checked)} /><span><strong>Créer une vidéo sur un fond</strong><small>Associer un audio et une image ou un fond vidéo.</small></span></label>
      <label className="studio-check"><input type="checkbox" checked={options.transcribe && !hasTranscript} disabled={hasTranscript} onChange={(event) => change("transcribe", event.target.checked)} /><span><strong>Transcrire le média</strong><small>{hasTranscript ? "Le texte fourni sera utilisé ; aucune transcription cloud ne sera lancée." : "Obtenir le texte de l’audio ou de la vidéo."}</small></span></label>
      <label className="studio-check"><input type="checkbox" checked={options.subtitles} onChange={(event) => change("subtitles", event.target.checked)} /><span><strong>Créer les sous-titres</strong><small>{hasTranscript ? "Synchroniser le texte fourni avec la parole." : "Utiliser le résultat de la transcription."}</small></span></label>
      <label className="studio-check"><input type="checkbox" checked={options.shorts} disabled={hasVideo} onChange={(event) => change("shorts", event.target.checked)} /><span><strong>Créer des extraits courts</strong><small>Proposer des extraits audio de moins de trois minutes.</small></span></label>
      <label className="studio-check"><input type="checkbox" checked={options.audio_review} disabled={hasVideo} onChange={(event) => change("audio_review", event.target.checked)} /><span><strong>{options.shorts ? "Vérifier les extraits et ajuster l’audio" : "Faire une retouche audio"}</strong><small>{options.shorts ? "Choisir les extraits, leurs titres et leurs bornes avant l’export." : "Le projet attendra vos réglages de coupe, volume et fondus."}</small></span></label>
      <label className="studio-check"><input type="checkbox" checked={options.subtitle_review} disabled={!options.subtitles && !options.shorts && !hasTranscript} onChange={(event) => change("subtitle_review", event.target.checked)} /><span><strong>{options.subtitles ? "Relire avant le rendu" : "Relire le texte avant l’export"}</strong><small>{options.subtitles ? "Écouter et corriger les sous-titres avant de continuer." : "Vérifier la transcription qui accompagne les extraits et résultats."}</small></span></label>
    </div>
    {hasVideo && <p className="studio-small">Cette vidéo est déjà montée : sa durée et sa piste sonore sont conservées. Les retouches et extraits concernent les sources audio.</p>}
    {(options.transcribe || options.shorts || options.ai_correction || options.subtitles) && <div className="studio-form-grid">
      {options.transcribe && !hasTranscript && <label>Mode de transcription<select value={options.transcription_mode} onChange={(event) => change("transcription_mode", event.target.value as "local" | "cloud")}><option value="local">Sur le serveur — sans appel IA facturé</option><option value="cloud" disabled={capabilities?.cloud_available === false}>Cloud — coût indiqué au devis</option></select><span className="studio-field-hint">Le traitement local peut être plus long. Le texte reste à relire.</span></label>}
      {options.shorts && <label>Proposition des extraits<select value={options.shorts_mode} onChange={(event) => change("shorts_mode", event.target.value as "local" | "ai")}><option value="local">Découpage local et titres depuis le texte</option><option value="ai" disabled={capabilities?.shorts_ai_available === false}>Analyse IA et titres — avec devis</option></select></label>}
      {options.subtitles && <label className="studio-check studio-field-wide"><input type="checkbox" checked={options.ai_correction} disabled={capabilities?.ai_correction_available === false} onChange={(event) => change("ai_correction", event.target.checked)} /><span><strong>Demander une correction IA des sous-titres</strong><small>Option facturée et incluse dans le devis. Vous pourrez relire les propositions avant de les valider.</small></span></label>}
      <label className="studio-field-wide">Mots et noms à reconnaître (facultatif)<textarea dir="auto" value={(options.glossary_terms || []).join("\n")} maxLength={12000} placeholder={"Un nom propre\nUn terme arabe\nUne orthographe à conserver"} onChange={(event) => change("glossary_terms", event.target.value.split(/\r?\n/).slice(0, 100))} /><span className="studio-field-hint">Un terme par ligne, jusqu’à 100 termes de 120 caractères. Ces indications accompagnent la transcription cloud et la correction IA.</span></label>
    </div>}
    {!hasTranscript && !options.transcribe && (options.subtitles || options.shorts) && <p className="studio-warning">Ajoutez un texte fourni ou activez la transcription pour cette opération.</p>}
  </>;
}

function Dialog({ title, description, onClose, children, busy = false }: { title: string; description?: string; onClose: () => void; children: ReactNode; busy?: boolean }) {
  const panel = useRef<HTMLDivElement>(null);
  const titleId = useRef(`studio-dialog-${crypto.randomUUID()}`);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    panel.current?.focus();
    const before = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = before; previous?.focus(); };
  }, []);
  return <div className="studio-overlay" onKeyDown={(event) => {
    if (event.key === "Escape" && !busy) onClose();
    if (event.key !== "Tab") return;
    const focusable = panel.current?.querySelectorAll<HTMLElement>('button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary');
    if (!focusable?.length) return;
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || document.activeElement === panel.current)) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }}><div className="studio-dialog" role="dialog" aria-modal="true" aria-labelledby={titleId.current} tabIndex={-1} ref={panel}><header><div><h2 id={titleId.current}>{title}</h2>{description && <p>{description}</p>}</div><button className="studio-dialog-close" aria-label="Fermer" type="button" disabled={busy} onClick={onClose}>×</button></header>{children}</div></div>;
}

function RowEditor({ row, capabilities, onClose, onSaved }: { row: StudioRow; capabilities: StudioCapabilities | null; onClose: () => void; onSaved: (row: StudioRow) => void }) {
  const [title, setTitle] = useState(row.title);
  const [options, setOptions] = useState<StudioOptions>({ ...preset("batch"), ...row.options });
  const [background, setBackground] = useState<File | null>(null);
  const [transcript, setTranscript] = useState<File | null>(null);
  const [voice, setVoice] = useState<File | null>(null);
  const [removeVoice, setRemoveVoice] = useState(false);
  const [removeBackground, setRemoveBackground] = useState(false);
  const [removeTranscript, setRemoveTranscript] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true); setError("");
    try {
      if (removeBackground && row.background) await studioApi.removeMedia(row.id, "background");
      if (removeTranscript && row.transcript) await studioApi.removeMedia(row.id, "transcript");
      if (removeVoice && row.voice) await studioApi.removeMedia(row.id, "voice");
      if (background) await studioApi.uploadMedia(row.id, "background", background);
      if (transcript) await studioApi.uploadMedia(row.id, "transcript", transcript);
      if (voice) await studioApi.uploadMedia(row.id, "voice", voice);
      const updated = await studioApi.updateRow(row.id, title, { ...options, title });
      onSaved(updated);
    } catch (reason) { setError(errorMessage(reason)); } finally { setSaving(false); }
  }
  return <Dialog title="Préparer ce projet" description={row.source.filename} onClose={onClose} busy={saving}><form onSubmit={save}>
    {row.source.url && (row.source.has_video ? <video className="studio-preview" controls preload="metadata" src={row.source.url} /> : <audio className="studio-preview" controls preload="metadata" src={row.source.url} />)}
    <label>Titre<input required maxLength={180} value={title} onChange={(event) => setTitle(event.target.value)} /></label>
    <div className="studio-form-grid" style={{ marginTop: 18 }}>
      {!row.source.has_video && <label>Fond image ou vidéo<input type="file" accept="image/png,image/jpeg,image/webp,video/mp4,video/quicktime,.mov" onChange={(event) => { setBackground(event.target.files?.[0] || null); setRemoveBackground(false); }} />{row.background && <span className="studio-field-hint">Actuel : {row.background.filename} <button type="button" className="studio-link-button" onClick={() => { setRemoveBackground(!removeBackground); setBackground(null); }}>{removeBackground ? "Conserver" : "Retirer"}</button>{removeBackground && " — sera retiré"}</span>}</label>}
      <label>Votre texte ou vos sous-titres<input type="file" accept=".txt,.srt,.vtt" onChange={(event) => { setTranscript(event.target.files?.[0] || null); setRemoveTranscript(false); }} />{row.transcript && <span className="studio-field-hint">Actuel : {row.transcript.filename} <button type="button" className="studio-link-button" onClick={() => { setRemoveTranscript(!removeTranscript); setTranscript(null); }}>{removeTranscript ? "Conserver" : "Retirer"}</button>{removeTranscript && " — sera retiré"}</span>}</label>
    </div>
    <div style={{ marginTop: 20 }}><OptionFields options={options} onChange={setOptions} capabilities={capabilities} hasTranscript={Boolean(transcript || (row.transcript && !removeTranscript))} hasVideo={row.source.has_video} /></div>
    {!row.source.has_video && options.audio_review && <label style={{ marginTop: 18 }}>Voix d’introduction ou de conclusion (facultatif)<input type="file" accept="audio/*,.ogg,.opus,.aac" onChange={(event) => { setVoice(event.target.files?.[0] || null); setRemoveVoice(false); }} />{row.voice && <span className="studio-field-hint">Actuel : {row.voice.filename} <button type="button" className="studio-link-button" onClick={() => { setRemoveVoice(!removeVoice); setVoice(null); }}>{removeVoice ? "Conserver" : "Retirer"}</button>{removeVoice && " — sera retiré"}</span>}<span className="studio-field-hint">Choisissez sa position pendant la revue audio. Sa durée compte dans la limite des extraits.</span></label>}
    {error && <p className="studio-inline-error" role="alert">{error}</p>}
    <div className="studio-dialog-footer"><button className="button secondary" type="button" disabled={saving} onClick={onClose}>Annuler</button><button className="button accent" type="submit" disabled={saving}>{saving ? "Enregistrement…" : "Enregistrer les réglages"}</button></div>
  </form></Dialog>;
}

function ClipEffects({ clip, onChange, hasVoice }: { clip: StudioClip; onChange: (settings: StudioAudioSettings) => void; hasVoice: boolean }) {
  const value: StudioAudioSettings = clip.audio_settings || { keep_ranges: [[0, clip.end - clip.start]], gain_db: 0, normalize: false, fade_in_seconds: 0, fade_out_seconds: 0, voice_position: "intro" };
  return <details className="studio-field-wide" style={{ padding: "10px 0 15px" }}><summary style={{ cursor: "pointer", fontSize: ".875rem" }}>Volume et fondus de cet extrait</summary><div className="studio-form-grid" style={{ marginTop: 12 }}>
    <label>Volume (dB)<input type="number" min="-24" max="12" step=".5" value={value.gain_db} onChange={(event) => onChange({ ...value, gain_db: Number(event.target.value) })} /></label>
    <label className="studio-check"><input type="checkbox" checked={value.normalize} onChange={(event) => onChange({ ...value, normalize: event.target.checked })} />Normaliser le niveau sonore</label>
    <label>Fondu d’entrée (s)<input type="number" min="0" max="5" step=".1" value={value.fade_in_seconds} onChange={(event) => onChange({ ...value, fade_in_seconds: Number(event.target.value) })} /></label>
    <label>Fondu de sortie (s)<input type="number" min="0" max="5" step=".1" value={value.fade_out_seconds} onChange={(event) => onChange({ ...value, fade_out_seconds: Number(event.target.value) })} /></label>
    {hasVoice && <label>Placer la voix ajoutée<select value={value.voice_position || "intro"} onChange={(event) => onChange({ ...value, voice_position: event.target.value as "intro" | "outro" })}><option value="intro">Au début de l’extrait</option><option value="outro">À la fin de l’extrait</option></select></label>}
    {hasVoice && <label className="studio-field-wide">Texte de la voix ajoutée (facultatif)<textarea dir="auto" maxLength={2000} value={value.voice_text || ""} onChange={(event) => onChange({ ...value, voice_text: event.target.value })} /><span className="studio-field-hint">Ce texte accompagne l’introduction ou la conclusion dans les sous-titres.</span></label>}
  </div></details>;
}

function ReviewEditor({ row, onClose, onSaved }: { row: StudioRow; onClose: () => void; onSaved: (row: StudioRow) => void }) {
  const [review, setReview] = useState<StudioReview | null>(null);
  const [document, setDocument] = useState<StudioReview["document"]>({});
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const player = useRef<HTMLAudioElement | HTMLVideoElement | null>(null);
  useEffect(() => { let active = true; studioApi.review(row.id).then((value) => { if (active) { setReview(value); setDocument(value.document); } }).catch((reason) => { if (active) setError(errorMessage(reason)); }); return () => { active = false; }; }, [row.id]);
  const audioSettings: StudioAudioSettings = document.audio_settings || { keep_ranges: [[0, document.duration_seconds || row.source.duration_seconds]], gain_db: 0, normalize: false, fade_in_seconds: 0, fade_out_seconds: 0 };
  function cue(index: number, update: Partial<StudioCue>) { setDocument((current) => ({ ...current, cues: (current.cues || []).map((value, i) => i === index ? { ...value, ...update } : value) })); }
  function clip(index: number, update: Partial<StudioClip>) { setDocument((current) => ({ ...current, clips: (current.clips || []).map((value, i) => {
    if (i !== index) return value;
    const next = { ...value, ...update };
    if ((update.start !== undefined || update.end !== undefined) && next.audio_settings) next.audio_settings = { ...next.audio_settings, keep_ranges: [[0, next.end - next.start]] };
    return next;
  }) })); }
  function hear(start: number) { if (player.current) { player.current.currentTime = Math.max(0, start); void player.current.play().catch(() => undefined); } }
  async function save() {
    setError("");
    const max = document.duration_seconds || row.source.duration_seconds;
    if (review?.kind === "subtitles" && (document.cues || []).some((value) => !Number.isFinite(value.start) || !Number.isFinite(value.end) || value.start < 0 || value.end <= value.start || value.end > max + .1 || !value.text.trim())) { setError("Vérifiez le texte et les bornes de chaque sous-titre : début positif, fin après le début et dans la durée du média."); return; }
    if (review?.kind === "clips") {
      const selected = (document.clips || []).filter((value) => value.selected !== false);
      if (!selected.length || selected.some((value) => !value.title.trim() || !Number.isFinite(value.start) || !Number.isFinite(value.end) || value.start < 0 || value.end <= value.start || value.end - value.start + (row.voice?.duration_seconds || 0) > 179 || value.end > max + .1)) { setError("Sélectionnez au moins un extrait avec un titre et une durée maximale de 179 secondes, voix ajoutée comprise. Une seconde de marge garantit une sortie de moins de trois minutes."); return; }
    }
    if (review?.kind === "audio" && (!audioSettings.keep_ranges.length || audioSettings.keep_ranges.some(([start, end]) => !Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start || end > max + .1))) { setError("Les passages conservés doivent avoir une fin après leur début et rester dans la durée de l’audio."); return; }
    setSaving(true);
    try { onSaved(await studioApi.continue(row.id, review?.kind === "audio" ? { ...document, audio_settings: audioSettings } : document)); } catch (reason) { setError(errorMessage(reason)); } finally { setSaving(false); }
  }
  const title = review?.kind === "audio" ? "Retoucher l’audio" : review?.kind === "clips" ? "Vérifier les extraits" : "Relire les sous-titres";
  return <Dialog title={title} description={row.title} onClose={onClose} busy={saving}>
    {!review ? <p>{error || "Chargement de la revue…"}</p> : <>
      {review.media_url && (row.source.has_video && !/\/artifacts\/audio(?:$|[?#])/.test(review.media_url) ? <video className="studio-preview" controls preload="metadata" src={review.media_url} ref={(element) => { player.current = element; }} /> : <audio className="studio-preview" controls preload="metadata" src={review.media_url} ref={(element) => { player.current = element; }} />)}
      {document.warnings && document.warnings.length > 0 && <div className="studio-warning">{document.warnings.map((warning, index) => <p key={index}>{typeof warning === "string" ? warning : warning.reason || warning.message || "Une zone doit être vérifiée."}</p>)}</div>}
      {review.kind === "subtitles" && <><p>Écoutez les passages et corrigez le texte ou les repères en secondes. Les zones incertaines sont signalées.</p><div className="studio-cues">{(document.cues || []).map((value, index) => <div className={`studio-cue ${value.uncertain || value.uncertainty || value.uncertainty_reason || value.warning ? "is-uncertain" : ""}`} key={value.id ?? index}>
        <label>Début (s)<input type="number" step="0.01" min="0" value={Number.isFinite(value.start) ? value.start : ""} onChange={(event) => cue(index, { start: event.target.value === "" ? NaN : Number(event.target.value) })} /><button className="studio-link-button" type="button" onClick={() => hear(value.start)}>Écouter</button></label>
        <label>Fin (s)<input type="number" step="0.01" min="0" value={Number.isFinite(value.end) ? value.end : ""} onChange={(event) => cue(index, { end: event.target.value === "" ? NaN : Number(event.target.value) })} /></label>
        <label>Sous-titre {index + 1}<textarea aria-label={`Sous-titre ${index + 1}`} dir="auto" value={value.text} onChange={(event) => cue(index, { text: event.target.value })} />{value.original_text && value.original_text !== value.text && <span className="studio-field-hint">Avant correction : {value.original_text} <button className="studio-link-button" type="button" onClick={() => cue(index, { text: value.original_text || value.text })}>Rétablir</button></span>}{value.suggested_text && value.suggested_text !== value.text && <span className="studio-field-hint">Proposition : {value.suggested_text} <button className="studio-link-button" type="button" onClick={() => cue(index, { text: value.suggested_text || value.text })}>Utiliser</button></span>}</label>
        {(value.uncertain || value.uncertainty || value.uncertainty_reason || value.warning) && <span className="studio-cue-warning">{value.uncertainty_reason || value.uncertainty || value.warning || "Synchronisation à vérifier à l’écoute."}</span>}
      </div>)}</div></>}
      {review.kind === "clips" && <><p>Choisissez les extraits, ajustez leur titre et leurs bornes. Chaque extrait sélectionné doit durer au plus 179 secondes, voix ajoutée comprise, pour conserver une marge sous les trois minutes.</p><div className="studio-ranges">{(document.clips || []).map((value, index) => <div className="studio-range" key={value.id ?? index}>
        <label>Titre de l’extrait {index + 1}<input value={value.title} maxLength={180} onChange={(event) => clip(index, { title: event.target.value })} /></label>
        <label>Début (s)<input type="number" step=".01" min="0" value={Number.isFinite(value.start) ? value.start : ""} onChange={(event) => clip(index, { start: event.target.value === "" ? NaN : Number(event.target.value) })} /></label>
        <label>Fin (s)<input type="number" step=".01" min="0" value={Number.isFinite(value.end) ? value.end : ""} onChange={(event) => clip(index, { end: event.target.value === "" ? NaN : Number(event.target.value) })} /></label>
        <div><label className="studio-check"><input type="checkbox" checked={value.selected !== false} onChange={(event) => clip(index, { selected: event.target.checked })} />Conserver</label><button className="studio-link-button" type="button" onClick={() => hear(value.start)}>Écouter · {duration(value.end - value.start)}</button></div>
        <ClipEffects clip={value} onChange={(settings) => clip(index, { audio_settings: settings })} hasVoice={Boolean(row.voice)} />
      </div>)}</div></>}
      {review.kind === "audio" && <>
        <p>Conservez les passages utiles et ajustez le volume. L’original reste disponible. Les valeurs de début et fin sont exprimées en secondes.</p>
        <div className="studio-ranges">{audioSettings.keep_ranges.map(([start, end], index) => <div className="studio-range" key={index}><label>Passage {index + 1}<button className="button secondary" type="button" onClick={() => hear(start)}>Écouter ce passage</button></label><label>Début (s)<input type="number" min="0" step=".01" value={Number.isFinite(start) ? start : ""} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, keep_ranges: audioSettings.keep_ranges.map((value, i) => i === index ? [event.target.value === "" ? NaN : Number(event.target.value), value[1]] : value) } })} /></label><label>Fin (s)<input type="number" min="0" step=".01" value={Number.isFinite(end) ? end : ""} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, keep_ranges: audioSettings.keep_ranges.map((value, i) => i === index ? [value[0], event.target.value === "" ? NaN : Number(event.target.value)] : value) } })} /></label><button className="studio-link-button" type="button" disabled={audioSettings.keep_ranges.length === 1} onClick={() => setDocument({ ...document, audio_settings: { ...audioSettings, keep_ranges: audioSettings.keep_ranges.filter((_, i) => i !== index) } })}>Retirer</button></div>)}</div>
        <button className="studio-link-button" type="button" onClick={() => setDocument({ ...document, audio_settings: { ...audioSettings, keep_ranges: [...audioSettings.keep_ranges, [audioSettings.keep_ranges.at(-1)?.[1] || 0, document.duration_seconds || row.source.duration_seconds]] } })}>Ajouter un passage à conserver</button>
        <div className="studio-form-grid" style={{ marginTop: 20 }}>
          <label>Volume (dB)<input type="number" min="-24" max="12" step=".5" value={audioSettings.gain_db} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, gain_db: Number(event.target.value) } })} /></label>
          <label className="studio-check"><input type="checkbox" checked={audioSettings.normalize} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, normalize: event.target.checked } })} />Normaliser le niveau sonore</label>
          <label>Fondu d’entrée (s)<input type="number" min="0" max="5" step=".1" value={audioSettings.fade_in_seconds} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, fade_in_seconds: Number(event.target.value) } })} /></label>
          <label>Fondu de sortie (s)<input type="number" min="0" max="5" step=".1" value={audioSettings.fade_out_seconds} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, fade_out_seconds: Number(event.target.value) } })} /></label>
          {row.voice && <label>Placer la voix ajoutée<select value={audioSettings.voice_position || "intro"} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, voice_position: event.target.value as "intro" | "outro" } })}><option value="intro">Au début</option><option value="outro">À la fin</option></select></label>}
          {row.voice && <label className="studio-field-wide">Texte de la voix ajoutée (facultatif)<textarea dir="auto" maxLength={2000} value={audioSettings.voice_text || ""} onChange={(event) => setDocument({ ...document, audio_settings: { ...audioSettings, voice_text: event.target.value } })} /><span className="studio-field-hint">Ce texte accompagne l’introduction ou la conclusion dans les sous-titres.</span></label>}
        </div>
      </>}
      <p className="studio-small" style={{ marginTop: 18 }}>Médias disponibles jusqu’au {date(review.expires_at)}. Les autres projets continuent pendant cette revue.</p>
      {error && <p className="studio-inline-error" role="alert">{error}</p>}
      <div className="studio-dialog-footer"><button className="button secondary" type="button" disabled={saving} onClick={onClose}>Reprendre plus tard</button><button className="button accent" type="button" disabled={saving} onClick={() => void save()}>{saving ? "Enregistrement…" : "Valider et continuer"}</button></div>
    </>}
  </Dialog>;
}

type UploadDraft = { key: string; source: File; background: string; transcript: string; title: string };
const fileKey = (file: File) => `${file.name}:${file.size}:${file.lastModified}`;

function locationState() {
  const hash = window.location.hash;
  const batchId = hash.match(/^#studio\/batch\/([a-f0-9]{32})$/)?.[1] || null;
  const tool = hash.match(/^#studio\/(montage|transcription|subtitles|clips)$/)?.[1] as StudioTool | undefined;
  return { batchId, tool: tool || "batch" as StudioTool, prepare: hash === "#studio" || Boolean(tool) };
}

export function Studio() {
  const [location, setLocation] = useState(locationState);
  const [capabilities, setCapabilities] = useState<StudioCapabilities | null>(null);
  const [batches, setBatches] = useState<StudioBatch[]>([]);
  const [batch, setBatch] = useState<StudioBatch | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [quote, setQuote] = useState<StudioQuote | null>(null);
  const [accepted, setAccepted] = useState(false);
  const [editing, setEditing] = useState<StudioRow | null>(null);
  const [reviewing, setReviewing] = useState<StudioRow | null>(null);
  const [drafts, setDrafts] = useState<UploadDraft[]>([]);
  const [backgrounds, setBackgrounds] = useState<File[]>([]);
  const [transcripts, setTranscripts] = useState<File[]>([]);
  const [batchTitle, setBatchTitle] = useState("");
  const [options, setOptions] = useState<StudioOptions>(() => preset(location.tool));
  const [showImport, setShowImport] = useState(location.prepare);
  const [uploadProgress, setUploadProgress] = useState("");
  const [reusing, setReusing] = useState<StudioRow | null>(null);
  const [reuseKind, setReuseKind] = useState("video");
  const [reuseOptions, setReuseOptions] = useState<StudioOptions>(preset("subtitles"));
  const importInput = useRef<HTMLInputElement>(null);
  const [pollingError, setPollingError] = useState(false);
  const activeLocation = useRef(location.batchId);
  const createdBatch = useRef<string | null>(null);
  const currentTool = toolInfo.find((value) => value.id === location.tool);

  function invalidateQuote() { setQuote(null); setAccepted(false); }
  function updateBatch(value: StudioBatch) { setBatch(value); setBatches((items) => [value, ...items.filter((item) => item.id !== value.id)]); }
  function updateRow(value: StudioRow) {
    setBatch((current) => current ? { ...current, rows: current.rows.map((row) => row.id === value.id ? value : row) } : current);
    invalidateQuote();
  }
  function openBatch(batchId: string) { window.location.hash = `studio/batch/${batchId}`; }
  async function refresh() {
    const batchId = activeLocation.current;
    if (batchId) { const value = await studioApi.batch(batchId); if (activeLocation.current === batchId) updateBatch(value); }
    else { const values = await studioApi.batches(); if (!activeLocation.current) setBatches(values); }
  }
  useEffect(() => {
    const change = () => setLocation(locationState());
    window.addEventListener("hashchange", change);
    studioApi.capabilities().then(setCapabilities).catch((reason) => setError(errorMessage(reason)));
    return () => window.removeEventListener("hashchange", change);
  }, []);
  useEffect(() => {
    activeLocation.current = location.batchId;
    setSelected(new Set()); invalidateQuote(); setError(""); setLoading(true); setBatch(null);
    setShowImport(location.prepare);
    if (location.prepare) { setOptions(preset(location.tool)); createdBatch.current = null; }
    let alive = true;
    void refresh().catch((reason) => { if (alive) setError(errorMessage(reason)); }).finally(() => { if (alive) setLoading(false); });
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      void refresh().then(() => { setPollingError(false); }).catch(() => { setPollingError(true); });
    }, 5000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [location.batchId, location.prepare, location.tool]);
  useEffect(() => {
    if (!batch) return;
    setSelected((current) => new Set([...current].filter((rowId) => batch.rows.some((row) => row.id === rowId && editable(row)))));
  }, [batch]);

  function chooseSources(files: File[]) {
    const room = (capabilities?.max_rows || 20) - (batch?.rows.length || 0);
    if (files.length > room) { setError(`Ce lot peut encore accueillir ${room} projet${room > 1 ? "s" : ""}.`); return; }
    setDrafts(files.map((file) => ({ key: fileKey(file), source: file, title: titleFrom(file.name), background: backgrounds.find((value) => stem(value.name) === stem(file.name)) ? fileKey(backgrounds.find((value) => stem(value.name) === stem(file.name))!) : "", transcript: transcripts.find((value) => stem(value.name) === stem(file.name)) ? fileKey(transcripts.find((value) => stem(value.name) === stem(file.name))!) : "" })));
    setError("");
  }
  function chooseCompanions(files: File[], role: "background" | "transcript") {
    if (role === "background") setBackgrounds(files); else setTranscripts(files);
    setDrafts((current) => current.map((value) => ({ ...value, [role]: files.find((file) => stem(file.name) === stem(value.source.name)) ? fileKey(files.find((file) => stem(file.name) === stem(value.source.name))!) : "" })));
  }
  async function upload(event: FormEvent) {
    event.preventDefault(); if (!drafts.length) return;
    if (capabilities && drafts.some((draft) => [draft.source, backgrounds.find((file) => fileKey(file) === draft.background), transcripts.find((file) => fileKey(file) === draft.transcript)].some((file) => file && file.size > capabilities.max_upload_bytes))) { setError(`Un fichier dépasse la limite de ${bytes(capabilities.max_upload_bytes)}.`); return; }
    setBusy(true); setError(""); setNotice(""); invalidateQuote();
    let batchId = location.batchId || createdBatch.current;
    let completed = 0;
    const failed: UploadDraft[] = [];
    const failures: string[] = [];
    try {
      if (!batchId) { const value = await studioApi.createBatch(batchTitle.trim() || `${currentTool?.title || "Lot de création"} — ${new Intl.DateTimeFormat("fr", { dateStyle: "short" }).format(new Date())}`); batchId = value.id; createdBatch.current = value.id; }
      for (let index = 0; index < drafts.length; index++) {
        const draft = drafts[index];
        setUploadProgress(`Import ${index + 1} / ${drafts.length} — ${draft.source.name}`);
        try {
          const hasVideo = /\.(mp4|mov|webm)$/i.test(draft.source.name);
          await studioApi.uploadRow(batchId, draft.source, { ...options, title: draft.title, ...(hasVideo ? { montage: false, shorts: false, audio_review: false } : {}) }, backgrounds.find((file) => fileKey(file) === draft.background), transcripts.find((file) => fileKey(file) === draft.transcript));
          completed++;
        } catch (reason) { failed.push(draft); failures.push(`${draft.source.name} : ${errorMessage(reason)}`); }
      }
      setDrafts(failed);
      const value = await studioApi.batch(batchId); updateBatch(value);
      if (completed) setNotice(`${completed} projet${completed > 1 ? "s" : ""} importé${completed > 1 ? "s" : ""}. Vérifiez les réglages, sélectionnez les projets puis demandez le devis.`);
      if (failures.length) { setError(failures.join("\n")); setShowImport(true); }
      else { openBatch(batchId); setShowImport(false); }
    } catch (reason) { setError(errorMessage(reason)); } finally { setBusy(false); setUploadProgress(""); }
  }
  async function getQuote() {
    if (!batch || !selected.size) return;
    setBusy(true); setError(""); setAccepted(false);
    try { setQuote(await studioApi.quote(batch.id, [...selected])); } catch (reason) { setError(errorMessage(reason)); setQuote(null); } finally { setBusy(false); }
  }
  async function launch() {
    if (!batch || !quote || !accepted) return;
    setBusy(true); setError("");
    try { updateBatch(await studioApi.launch(batch.id, quote.id, accepted)); setSelected(new Set()); invalidateQuote(); setNotice("La sélection est lancée. Vous pouvez fermer cette page et retrouver la progression dans vos lots."); } catch (reason) { setError(errorMessage(reason)); invalidateQuote(); } finally { setBusy(false); }
  }
  async function act(row: StudioRow, action: "cancel" | "retry") {
    if (action === "cancel" && !window.confirm(`Annuler les prochaines étapes de « ${row.title} » ? Les traitements déjà effectués restent comptabilisés.`)) return;
    const failedKind = row.steps.find((step) => step.state === "failed")?.kind;
    const paidRetry = action === "retry" && (failedKind === "proofread" || failedKind === "transcribe" && row.options.transcription_mode === "cloud" || failedKind === "clips" && row.options.shorts_mode === "ai");
    if (paidRetry && !window.confirm(`Reprendre « ${row.title} » peut nécessiter un nouvel appel IA si la réponse précédente n’a pas été sauvegardée. Autoriser la reprise dans le plafond initial de ${money(row.estimated_amount, row.currency)} ? Les coûts déjà engagés restent comptabilisés.`)) return;
    setBusy(true); setError("");
    try { updateRow(action === "retry" ? await studioApi.retry(row.id, paidRetry) : await studioApi.cancel(row.id)); await refresh(); } catch (reason) { setError(errorMessage(reason)); } finally { setBusy(false); }
  }
  async function importArchive(file: File) {
    setBusy(true); setError("");
    try { const value = await studioApi.importArchive(file); updateBatch(value); openBatch(value.id); setNotice("L’archive est restaurée. Les médias et résultats disponibles sont repris sans nouveau traitement IA."); } catch (reason) { setError(errorMessage(reason)); } finally { setBusy(false); if (importInput.current) importInput.current.value = ""; }
  }
  async function reuse() {
    if (!batch || !reusing) return;
    setBusy(true); setError("");
    try { await studioApi.reuse(batch.id, reusing.id, reuseKind, reuseOptions); setReusing(null); await refresh(); setNotice("Le résultat est ajouté comme nouveau projet. Choisissez ses opérations puis demandez son devis."); } catch (reason) { setError(errorMessage(reason)); } finally { setBusy(false); }
  }

  const rows = batch?.rows || [];
  const ready = rows.filter(editable);
  const hasResults = rows.some((row) => row.results.length > 0);
  const selectedRows = rows.filter((row) => selected.has(row.id));
  return <section className="studio">
    <header className="studio-heading"><div><span className="eyebrow">Atelier de création · V3</span><h1>{batch?.title || currentTool?.title || (location.prepare ? "Préparer un lot" : "Vos outils et vos lots")}</h1><p>{batch ? "Chaque projet avance à son rythme. Retrouvez ici ses réglages, les étapes à relire et ses résultats." : "Utilisez un outil seul ou combinez les opérations. Choisissez les projets et consultez leur coût avant de les lancer."}</p></div><div className="studio-heading-actions">{location.batchId || location.prepare ? <a className="button secondary" href="#tools">Mes outils et lots</a> : null}<button className="button secondary" disabled={busy} type="button" onClick={() => importInput.current?.click()}>Restaurer un .dars</button><input hidden ref={importInput} type="file" accept=".dars" onChange={(event) => { const file = event.target.files?.[0]; if (file) void importArchive(file); }} /></div></header>
    <Help />
    {error && <p className="studio-inline-error" role="alert" style={{ whiteSpace: "pre-wrap" }}>{error}</p>}
    {notice && <p className="studio-notice" role="status">{notice}</p>}
    {!location.batchId && !location.prepare && <StudioTools />}
    {showImport && <section className="studio-panel"><h2>{batch ? "Ajouter des projets au lot" : "Déposer et associer vos médias"}</h2><p>Un fichier source crée un projet. Les fichiers portant le même nom sont proposés ensemble ; vous pouvez modifier chaque association.</p><form onSubmit={upload}>
      {!batch && <label style={{ marginBottom: 18 }}>Nom du lot<input value={batchTitle} onChange={(event) => setBatchTitle(event.target.value)} maxLength={180} placeholder={currentTool?.title || "Extraits du prochain cours"} /></label>}
      <div className="studio-form-grid"><label className="studio-field-wide">Audios ou vidéos sources<input type="file" multiple accept={sourceAccept} disabled={busy} onChange={(event) => chooseSources(Array.from(event.target.files || []))} /><span className="studio-field-hint">Jusqu’à {capabilities?.max_rows || 20} projets par lot{capabilities ? ` · ${bytes(capabilities.max_upload_bytes)} maximum par fichier` : ""}.</span></label><label>Images ou fonds vidéo<input type="file" multiple accept="image/png,image/jpeg,image/webp,video/mp4,video/quicktime,.mov" disabled={busy} onChange={(event) => chooseCompanions(Array.from(event.target.files || []), "background")} /></label><label>Textes ou sous-titres déjà prêts<input type="file" multiple accept=".txt,.srt,.vtt" disabled={busy} onChange={(event) => chooseCompanions(Array.from(event.target.files || []), "transcript")} /></label></div>
      {drafts.length > 0 && <div className="studio-associations"><table><caption className="studio-small" style={{ textAlign: "left", padding: "12px 0" }}>Vérifiez les associations avant l’import.</caption><thead><tr><th>Source / titre</th><th>Fond</th><th>Texte fourni</th></tr></thead><tbody>{drafts.map((draft) => <tr key={draft.key}><td><label><span className="studio-field-hint">{draft.source.name}</span><input value={draft.title} maxLength={180} required onChange={(event) => setDrafts((items) => items.map((item) => item.key === draft.key ? { ...item, title: event.target.value } : item))} aria-label={`Titre de ${draft.source.name}`} /></label></td><td><select aria-label={`Fond associé à ${draft.source.name}`} value={draft.background} onChange={(event) => setDrafts((items) => items.map((item) => item.key === draft.key ? { ...item, background: event.target.value } : item))}><option value="">Aucun fond</option>{backgrounds.map((file) => <option key={fileKey(file)} value={fileKey(file)}>{file.name}</option>)}</select></td><td><select aria-label={`Texte associé à ${draft.source.name}`} value={draft.transcript} onChange={(event) => setDrafts((items) => items.map((item) => item.key === draft.key ? { ...item, transcript: event.target.value } : item))}><option value="">Aucun texte fourni</option>{transcripts.map((file) => <option key={fileKey(file)} value={fileKey(file)}>{file.name}</option>)}</select></td></tr>)}</tbody></table></div>}
      <details style={{ marginTop: 20 }} open><summary style={{ cursor: "pointer", fontWeight: 600, marginBottom: 18 }}>Opérations communes au départ</summary><OptionFields options={options} onChange={setOptions} capabilities={capabilities} hasTranscript={drafts.length > 0 && drafts.every((draft) => Boolean(draft.transcript))} /><p className="studio-small">Vous pourrez ensuite modifier les opérations de chaque projet. Aucune opération payante ne démarre pendant l’import.</p></details>
      <div className="studio-actions" style={{ marginTop: 20 }}><button className="button accent" disabled={busy || !drafts.length} type="submit">{busy ? uploadProgress || "Import en cours…" : `Importer ${drafts.length || "les"} projet${drafts.length === 1 ? "" : "s"}`}</button>{batch && <button className="button secondary" disabled={busy} type="button" onClick={() => setShowImport(false)}>Fermer l’import</button>}</div>
    </form></section>}
    {loading ? <div className="studio-empty"><span className="loader" /><p>Chargement de vos lots…</p></div> : batch ? <>
      <div className="studio-toolbar"><div className="studio-actions"><label className="studio-check"><input type="checkbox" checked={ready.length > 0 && ready.every((row) => selected.has(row.id))} disabled={!ready.length || busy} onChange={(event) => { setSelected(new Set(event.target.checked ? ready.map((row) => row.id) : [])); invalidateQuote(); }} />Sélectionner les projets prêts</label><span className="studio-small">{selected.size} / {rows.length} sélectionné{selected.size > 1 ? "s" : ""}</span></div><div className="studio-actions"><button className="button secondary" disabled={busy || rows.length >= (capabilities?.max_rows || 20)} onClick={() => setShowImport(!showImport)} type="button">Ajouter des médias</button>{hasResults && <a className="button secondary" href={studioApi.downloadUrl(batch.id)} download>Télécharger le lot</a>}<a className="button secondary" href={studioApi.archiveUrl(batch.id)} download>Sauvegarder en .dars</a></div></div>
      {pollingError && <p className="studio-warning">Le suivi ne peut pas être actualisé pour le moment. Les traitements déjà lancés continuent sur le serveur.</p>}
      {!rows.length && <div className="studio-empty"><h2>Ce lot est prêt à recevoir vos médias</h2><p>Ajoutez un audio ou une vidéo pour préparer votre premier projet.</p></div>}
      <div className="studio-rows">{rows.map((row) => <article className={`studio-row ${selected.has(row.id) ? "is-selected" : ""}`} key={row.id}><div className="studio-row-top"><input type="checkbox" aria-label={`Sélectionner ${row.title}`} checked={selected.has(row.id)} disabled={!editable(row) || busy} onChange={(event) => { setSelected((current) => { const next = new Set(current); if (event.target.checked) next.add(row.id); else next.delete(row.id); return next; }); invalidateQuote(); }} /><div className="studio-row-heading"><h3>{row.title}</h3><p>{row.source.filename}{row.background ? ` · Fond : ${row.background.filename}` : ""}{row.transcript ? ` · Texte : ${row.transcript.filename}` : ""}</p></div><span className={`studio-state ${row.state}`}>{stateLabels[row.state] || row.state}</span></div><div className="studio-row-meta"><span>{duration(row.source.duration_seconds)}</span><span>Disponible jusqu’au {date(row.expires_at)}</span><span>Autorisé : {money(row.estimated_amount, row.currency)} · Confirmé : {money(row.confirmed_amount, row.currency)}</span></div>
        <ul className="studio-steps" aria-label="Étapes du projet">{row.steps.length ? row.steps.map((step) => <li className={step.state} key={step.id} title={step.message}>{stepLabels[step.kind] || "Traitement"}{step.state === "completed" ? " ✓" : ""}</li>) : <><li>{[row.options.montage && "Montage", row.options.transcribe && "Transcription", row.options.subtitles && "Sous-titres", row.options.shorts && "Extraits courts", row.options.audio_review && "Retouche audio"].filter(Boolean).join(" · ") || "Choisir les opérations"}</li></>}</ul>
        {row.state !== "draft" && <><progress value={Math.max(0, Math.min(1, row.progress))} max="1" aria-label={`Progression de ${row.title}`} /><p className="studio-row-message">{row.message || stateLabels[row.state]} · {Math.round(Math.max(0, Math.min(1, row.progress)) * 100)} %</p></>}
        <div className="studio-row-actions">{editable(row) && <button type="button" className="button secondary" disabled={busy} onClick={() => setEditing(row)}>Régler les opérations</button>}{row.state === "action_required" && <button type="button" className="button accent" disabled={busy} onClick={() => setReviewing(row)}>{row.review_kind === "audio" ? "Retoucher l’audio" : row.review_kind === "clips" ? "Vérifier les extraits" : "Relire les sous-titres"}</button>}{["queued", "running", "action_required"].includes(row.state) && <button type="button" className="studio-link-button" disabled={busy} onClick={() => void act(row, "cancel")}>Annuler la suite</button>}{row.state === "failed" && <button type="button" className="button secondary" disabled={busy} onClick={() => void act(row, "retry")}>Reprendre le traitement</button>}{row.state === "completed" && row.results.some((result) => (result.mime_type.startsWith("video/") || result.mime_type.startsWith("audio/"))) && <button type="button" className="button secondary" disabled={busy} onClick={() => { const output = row.results.find((result) => result.mime_type.startsWith("video/")) || row.results.find((result) => result.kind.startsWith("clip_") && result.mime_type.startsWith("audio/")) || row.results.find((result) => result.mime_type.startsWith("audio/")); if (!output) return; setReuseKind(output.kind); setReuseOptions({ ...preset(output.mime_type.startsWith("video/") ? "subtitles" : "transcription"), glossary_terms: row.options.glossary_terms || [] }); setReusing(row); }}>Utiliser dans un autre outil</button>}</div>
        {row.results.length > 0 && <details className="studio-results" open={row.state === "completed"}><summary>{row.results.length} résultat{row.results.length > 1 ? "s" : ""} disponible{row.results.length > 1 ? "s" : ""}</summary><div className="studio-results-list">{row.results.map((result) => <a key={`${result.job_id}-${result.kind}`} href={result.url} download title={`Disponible jusqu’au ${date(result.expires_at)}`}>{result.filename} · {bytes(result.size_bytes)}</a>)}</div></details>}
      </article>)}</div>
      {ready.length > 0 && <div className="studio-toolbar"><p>{selectedRows.length ? `${selectedRows.length} projet${selectedRows.length > 1 ? "s" : ""} sera${selectedRows.length > 1 ? "ont" : ""} inclus dans le devis.` : "Sélectionnez les projets que vous souhaitez lancer."}</p><button className="button accent" disabled={busy || !selected.size} type="button" onClick={() => void getQuote()}>{busy ? "Veuillez patienter…" : "Voir le devis de la sélection"}</button></div>}
      {quote && <section className="studio-panel studio-price-panel" aria-label="Devis de la sélection"><h2>Vérifier avant de lancer</h2><p>Ce devis couvre uniquement les projets sélectionnés et les opérations ci-dessous.</p><table><thead><tr><th>Projet et opérations</th><th>Plafond</th></tr></thead><tbody>{quote.rows.map((value) => <tr key={value.row_id}><td><strong>{value.title}</strong><div className="studio-price-details">{value.operations.map((operation) => <div key={operation.step}>{operation.label} · {money(operation.amount, quote.currency)}</div>)}</div></td><td>{money(value.amount, quote.currency)}</td></tr>)}</tbody></table><div className="studio-price-total"><span>Plafond autorisé pour {quote.row_ids.length} projet{quote.row_ids.length > 1 ? "s" : ""}</span><strong>{money(quote.amount, quote.currency)}</strong></div><p className="studio-small">Valable jusqu’au {date(quote.expires_at)}. {quote.pricing_note || "Seuls les appels réellement effectués sont comptabilisés."} Retrouvez leur détail dans votre espace Coûts.</p><div className="studio-quote-actions"><label className="studio-check"><input type="checkbox" checked={accepted} onChange={(event) => setAccepted(event.target.checked)} /><span>Je valide ces opérations{Number(quote.amount) > 0 ? ` et un coût maximal de ${money(quote.max_amount || quote.amount, quote.currency)}` : " sans appel IA facturé"}.</span></label><button className="button accent" disabled={busy || !accepted || Date.parse(quote.expires_at) <= Date.now()} type="button" onClick={() => void launch()}>{busy ? "Lancement…" : "Lancer la sélection"}</button></div></section>}
    </> : <section className="studio-panel"><div className="studio-toolbar" style={{ marginTop: 0 }}><h2 style={{ marginBottom: 0 }}>Mes lots</h2><button type="button" className="studio-link-button" onClick={() => { void refresh().catch((reason) => setError(errorMessage(reason))); }}>Actualiser</button></div>{batches.length === 0 ? <div className="studio-empty"><h2>Votre premier lot commence ici</h2><p>Choisissez un outil ou déposez plusieurs médias. Vos projets et leur progression seront retrouvés dans cette liste.</p></div> : <div className="studio-batches">{batches.map((value) => <article className="studio-batch-card" key={value.id}><div><strong>{value.title}</strong><small>{value.rows.length} projet{value.rows.length > 1 ? "s" : ""} · Modifié le {date(value.updated_at)}</small></div><span className={`studio-state ${value.state}`}>{stateLabels[value.state]}</span><button type="button" className="button secondary" onClick={() => openBatch(value.id)}>Ouvrir</button></article>)}</div>}</section>}
    {editing && <RowEditor row={editing} capabilities={capabilities} onClose={() => setEditing(null)} onSaved={(value) => { updateRow(value); setEditing(null); setNotice("Réglages enregistrés. Le prochain devis tiendra compte des modifications."); }} />}
    {reviewing && <ReviewEditor row={reviewing} onClose={() => setReviewing(null)} onSaved={(value) => { updateRow(value); setReviewing(null); setNotice("La revue est enregistrée. Le traitement peut continuer."); }} />}
    {reusing && <Dialog title="Utiliser ce résultat" description={reusing.title} onClose={() => setReusing(null)} busy={busy}><label>Résultat source<select value={reuseKind} onChange={(event) => { setReuseKind(event.target.value); if (reusing.results.find((result) => result.kind === event.target.value)?.mime_type.startsWith("video/")) setReuseOptions({ ...reuseOptions, montage: false, shorts: false, audio_review: false }); }}>{reusing.results.filter((result) => (result.mime_type.startsWith("video/") || result.mime_type.startsWith("audio/"))).map((result) => <option key={result.kind} value={result.kind}>{result.filename}</option>)}</select></label><div style={{ marginTop: 18 }}><OptionFields options={reuseOptions} onChange={setReuseOptions} capabilities={capabilities} hasTranscript={reusing.results.some((result) => result.kind === "subtitles_srt")} hasVideo={Boolean(reusing.results.find((result) => result.kind === reuseKind)?.mime_type.startsWith("video/"))} /></div><p className="studio-small">Le résultat sera ajouté comme nouveau projet du lot, sans téléchargement intermédiaire. Aucun traitement payant ne démarre avant le devis.</p>{error && <p className="studio-inline-error" role="alert">{error}</p>}<div className="studio-dialog-footer"><button type="button" className="button secondary" disabled={busy} onClick={() => setReusing(null)}>Annuler</button><button type="button" className="button accent" disabled={busy} onClick={() => void reuse()}>{busy ? "Préparation…" : "Préparer le nouveau projet"}</button></div></Dialog>}
  </section>;
}
