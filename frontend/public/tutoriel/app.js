(() => {
  'use strict';
  const video = document.querySelector('#tutorial-video');
  const chapterLinks = Array.from(document.querySelectorAll('.chapter-link'));
  const chapterLabel = document.querySelector('#current-chapter');
  const status = document.querySelector('#seek-status');
  const error = document.querySelector('#playback-error');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  let pendingTime = null;
  let activeChapter = null;

  function markChapter(time) {
    const chapter = chapterLinks.reduce((current, link) => Number(link.dataset.seek) <= time + 0.15 ? link : current, chapterLinks[0]);
    if (!chapter || chapter === activeChapter) return;
    if (activeChapter) activeChapter.removeAttribute('aria-current');
    activeChapter = chapter;
    chapter.setAttribute('aria-current', 'true');
    chapterLabel.textContent = chapter.querySelector('.chapter-title').textContent;
  }

  function applyPendingSeek() {
    if (pendingTime === null || video.readyState < 1) return;
    const seconds = Number.isFinite(video.duration) ? Math.min(pendingTime, Math.max(0, video.duration - 0.1)) : pendingTime;
    video.currentTime = seconds;
    pendingTime = null;
    markChapter(seconds);
  }

  function seekTo(seconds, hash, scroll) {
    if (!Number.isFinite(seconds) || seconds < 0) return;
    pendingTime = seconds;
    markChapter(seconds);
    applyPendingSeek();
    if (hash) history.replaceState(null, '', hash);
    if (scroll) document.querySelector('#lecteur').scrollIntoView({ behavior: reducedMotion.matches ? 'auto' : 'smooth', block: 'center' });
    const stamp = `${Math.floor(seconds / 60)} min ${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
    status.textContent = `Vidéo positionnée à ${stamp}. ${video.paused ? 'Appuyez sur Lecture pour commencer.' : 'La lecture continue.'}`;
    // Seeking never starts playback: the viewer keeps control of the player.
  }

  document.querySelectorAll('[data-seek]').forEach(link => {
    link.addEventListener('click', event => {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      seekTo(Number(link.dataset.seek), link.hash, true);
    });
  });
  video.addEventListener('loadedmetadata', applyPendingSeek);
  video.addEventListener('timeupdate', () => markChapter(video.currentTime));
  video.addEventListener('seeked', () => markChapter(video.currentTime));
  video.addEventListener('error', () => { error.hidden = false; });
  video.querySelector('source').addEventListener('error', () => { error.hidden = false; });
  video.addEventListener('loadeddata', () => { error.hidden = true; });

  function restoreChapterLink() {
    const chapter = chapterLinks.find(link => `#${link.id}` === location.hash);
    if (chapter) seekTo(Number(chapter.dataset.seek), '', false);
  }
  window.addEventListener('hashchange', restoreChapterLink);
  markChapter(0);
  restoreChapterLink();
})();
