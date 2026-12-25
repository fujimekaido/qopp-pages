(() => {
  const box = document.querySelector('.ql-gallery');
  if (!box) return;
  const shots = [...box.querySelectorAll('img')];
  const count = box.querySelector('.ql-count');
  const play = box.querySelector('.ql-play');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  let index = 0, timer, running = !motion.matches;
  function show(delta) {
    index = (index + delta + shots.length) % shots.length;
    shots.forEach((shot, i) => shot.hidden = index !== i);
    count.textContent = (index + 1) + ' / ' + shots.length;
  }
  function update(active) {
    running = active;
    clearInterval(timer);
    if (active && !document.hidden) timer = setInterval(() => show(1), 5500);
    play.classList.toggle('paused', !running);
    play.setAttribute('aria-label', running ? 'Приостановить показ' : 'Запустить показ');
    count.setAttribute('aria-live', active ? 'off' : 'polite');
  }
  function step(delta) { update(false); show(delta); }
  box.querySelectorAll('button').forEach(button => button.hidden = false);
  box.querySelector('.ql-prev').onclick = () => step(-1);
  box.querySelector('.ql-next').onclick = () => step(1);
  play.onclick = () => update(!running);
  box.addEventListener('keydown', e => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault();
      step(e.key === 'ArrowLeft' ? -1 : 1);
    }
  });
  box.addEventListener('focusin', e => { if (e.target !== play) update(false); });
  motion.addEventListener('change', () => update(false));
  document.addEventListener('visibilitychange', () => update(running));
  show(0);
  update(running);
  const tabs = document.querySelectorAll('.ql-tabs a[href^="#"]');
  function mark() {
    const specs = document.querySelector('.ql-specs').getBoundingClientRect().top;
    tabs.forEach((a,i) => {
      if (i === Number(specs < innerHeight * .55)) a.setAttribute('aria-current','location');
      else a.removeAttribute('aria-current');
    });
  }
  addEventListener('scroll', mark, {passive:true});
  mark();
})();
