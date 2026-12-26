(function () {
  var ETAPES = window.POKER_ETAPES || [];
  if (!ETAPES.length) return;
  var ETAPES_JSON = JSON.stringify(ETAPES);
  var CLE = 'poker-timer-etat';
  var ctx = null;
  var sonActif = localStorage.getItem('poker-timer-son') !== '0';

  function duree(e) { return e.duree * 60; }
  function nbBlinds() {
    var n = 0;
    for (var k = 0; k < ETAPES.length; k++) { if (ETAPES[k].type === 'blind') n++; }
    return n;
  }
  function numeroBlind(i) {
    var n = 0;
    for (var k = 0; k <= i; k++) { if (ETAPES[k].type === 'blind') n++; }
    return n;
  }
  function fmt(secondes) {
    var m = Math.floor(secondes / 60), s = secondes % 60;
    return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }
  function charger() {
    var s = null;
    try { s = JSON.parse(localStorage.getItem(CLE)); } catch (err) {}
    if (!s || !s.etat || JSON.stringify(s.etapes) !== ETAPES_JSON) {
      s = { etapes: ETAPES, etat: { i: 0, reste: duree(ETAPES[0]), marche: false, fin: 0 } };
      localStorage.setItem(CLE, JSON.stringify(s));
    }
    return s.etat;
  }
  function sauver(etat) {
    localStorage.setItem(CLE, JSON.stringify({ etapes: ETAPES, etat: etat }));
  }
  function resteCourant(etat) {
    if (!etat.marche) return etat.reste;
    return Math.max(0, Math.round((etat.fin - Date.now()) / 1000));
  }
  function audio() {
    if (!ctx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (AC) {
        try { ctx = new AC(); } catch (err) { ctx = null; }
      }
    }
    if (ctx && ctx.state === 'suspended') ctx.resume();
    return ctx;
  }
  function bip(freq, retard, dureeSon) {
    var c = audio();
    if (!c) return;
    var o = c.createOscillator(), g = c.createGain();
    o.connect(g); g.connect(c.destination);
    o.type = 'square'; o.frequency.value = freq;
    var t = c.currentTime + retard;
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t + dureeSon);
    o.start(t); o.stop(t + dureeSon + 0.05);
  }
  function son() {
    if (!sonActif) return;
    bip(880, 0, 0.15);
    bip(880, 0.25, 0.15);
  }
  function text(id, value) {
    var el = document.getElementById(id);
    if (el && el.textContent !== value) el.textContent = value;
  }
  function afficher(etat) {
    if (!document.getElementById('t-temps')) return;
    var e = ETAPES[etat.i];
    text('t-temps', fmt(resteCourant(etat)));
    if (e.type === 'blind') {
      text('t-niveau', 'Niveau ' + numeroBlind(etat.i) + ' sur ' + nbBlinds());
      text('t-blinds', e.sb + ' / ' + e.bb);
    } else {
      text('t-niveau', 'Pause');
      text('t-blinds', '⏸');
    }
    var suivant = ETAPES[etat.i + 1];
    if (suivant) {
      text('t-suivant', 'Suivant : ' +
        (suivant.type === 'blind' ? suivant.sb + ' / ' + suivant.bb : 'Pause') +
        ' · ' + suivant.duree + ' min');
    } else {
      text('t-suivant', 'Dernière étape');
    }
    text('t-play', etat.marche ? '⏸ Pause'
      : (resteCourant(etat) <= 0 && etat.i === ETAPES.length - 1 ? '↺ Recommencer' : '▶ Démarrer'));
  }
  function tick() {
    var etat = charger();
    if (etat.marche && resteCourant(etat) <= 0) {
      if (etat.i < ETAPES.length - 1) {
        etat.i++;
        etat.reste = duree(ETAPES[etat.i]);
        etat.fin = Date.now() + etat.reste * 1000;
      } else {
        etat.marche = false;
        etat.reste = 0;
      }
      sauver(etat);
      son();
    }
    afficher(etat);
  }
  function aller(i) {
    var etat = charger();
    etat.i = Math.max(0, Math.min(ETAPES.length - 1, i));
    etat.reste = duree(ETAPES[etat.i]);
    etat.fin = Date.now() + etat.reste * 1000;
    sauver(etat);
    son();
    afficher(etat);
  }
  function lier(id, fn) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('click', fn);
  }
  lier('t-play', function () {
    audio();
    var etat = charger();
    if (etat.marche) {
      etat.reste = resteCourant(etat);
      etat.marche = false;
    } else {
      if (etat.reste <= 0) {
        etat.i = 0;
        etat.reste = duree(ETAPES[0]);
      }
      etat.marche = true;
      etat.fin = Date.now() + etat.reste * 1000;
    }
    sauver(etat);
    afficher(etat);
  });
  lier('t-prev', function () { aller(charger().i - 1); });
  lier('t-next', function () { aller(charger().i + 1); });
  lier('t-reset', function () {
    sauver({ i: 0, reste: duree(ETAPES[0]), marche: false, fin: 0 });
    afficher(charger());
  });
  var caseSon = document.getElementById('t-son');
  if (caseSon) {
    caseSon.checked = sonActif;
    caseSon.addEventListener('change', function () {
      sonActif = caseSon.checked;
      localStorage.setItem('poker-timer-son', sonActif ? '1' : '0');
    });
  }
  lier('t-son-test', function () { bip(880, 0, 0.15); bip(880, 0.25, 0.15); });
  lier('t-full', function () {
    if (document.fullscreenElement) { document.exitFullscreen(); }
    else if (document.documentElement.requestFullscreen) {
      document.documentElement.requestFullscreen();
    }
  });
  function deverrouillerAudio() {
    audio();
    if (ctx && ctx.state === 'running') {
      document.removeEventListener('pointerdown', deverrouillerAudio);
      document.removeEventListener('keydown', deverrouillerAudio);
    }
  }
  document.addEventListener('pointerdown', deverrouillerAudio);
  document.addEventListener('keydown', deverrouillerAudio);

  afficher(charger());
  setInterval(tick, 250);
})();
