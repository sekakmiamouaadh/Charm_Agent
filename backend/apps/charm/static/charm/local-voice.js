(() => {
  const start = document.getElementById('start');
  const stop = document.getElementById('stop');
  const status = document.getElementById('status');
  const audio = document.getElementById('audio');
  const sdk = window.LivekitClient;
  let room;

  const setStatus = (value) => { status.textContent = value; };
  const close = async () => {
    stop.disabled = true;
    if (room) {
      const active = room;
      room = null;
      await active.disconnect();
    }
    audio.replaceChildren();
    start.disabled = false;
    setStatus('Call ended');
  };
  start.addEventListener('click', async () => {
    start.disabled = true;
    setStatus('Connecting…');
    try {
      const csrf = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/)?.[1];
      const response = await fetch(document.body.dataset.tokenUrl, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': decodeURIComponent(csrf || '') },
        body: JSON.stringify({ language: document.getElementById('language').value }),
      });
      if (!response.ok) throw new Error('Could not authorize the voice call.');
      const { url, token } = await response.json();
      room = new sdk.Room();
      room.on(sdk.RoomEvent.TrackSubscribed, (track) => {
        if (track.kind === sdk.Track.Kind.Audio) audio.appendChild(track.attach());
      });
      room.on(sdk.RoomEvent.Disconnected, () => { close(); });
      await room.connect(url, token);
      await room.localParticipant.setMicrophoneEnabled(true);
      stop.disabled = false;
      setStatus('Listening. Speak to Charm.');
    } catch (error) {
      await close();
      setStatus(error.message || 'The call could not start.');
    }
  });
  stop.addEventListener('click', close);
})();
