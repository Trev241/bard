const socket = io();

const PLAY_SVG = `
  <svg viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg">
    <title>Play</title>
    <path
      d="M133,440a35.37,35.37,0,0,1-17.5-4.67c-12-6.8-19.46-20-19.46-34.33V111c0-14.37,7.46-27.53,19.46-34.33a35.13,35.13,0,0,1,35.77.45L399.12,225.48a36,36,0,0,1,0,61L151.23,434.88A35.5,35.5,0,0,1,133,440Z" />
  </svg>
`;
const PAUSE_SVG = `
  <svg viewBox="0 0 32 32" version="1.1" xmlns="http://www.w3.org/2000/svg">
    <title>Pause</title>
    <path d="M5.92 24.096q0 0.832 0.576 1.408t1.44 0.608h4.032q0.832 0 1.44-0.608t0.576-1.408v-16.16q0-0.832-0.576-1.44t-1.44-0.576h-4.032q-0.832 0-1.44 0.576t-0.576 1.44v16.16zM18.016 24.096q0 0.832 0.608 1.408t1.408 0.608h4.032q0.832 0 1.44-0.608t0.576-1.408v-16.16q0-0.832-0.576-1.44t-1.44-0.576h-4.032q-0.832 0-1.408 0.576t-0.608 1.44v16.16z"></path>
  </svg>
`;

const log = (data) => {
  const logContainer = document.getElementById("logContainer");
  const messageElement = document.createElement("p");
  messageElement.textContent = data.message;
  logContainer.appendChild(messageElement);
  // messageElement.scrollIntoView();
  logContainer.scrollTop = logContainer.scrollHeight;
};

const updatePlaylist = (data) => {
  const tbElement = document.getElementById("nextUp");
  if (!tbElement || !Array.isArray(data.queue)) return;
  tbElement.innerHTML = "";
  const countElement = document.getElementById("queueCount");
  if (countElement) {
    countElement.textContent = `${data.queue.length} track(s) lined up`;
  }
  let idx = 1;

  for (const track of data.queue.slice(1)) {
    tbElement.innerHTML += `
      <tr>
        <td class="faint hidden md:table-cell queue-index">${idx}.</td>
        <td>
          <div class="queue-track">
            <img class="queue-art" src="${track.thumbnail}" alt="" />
            <span class="queue-title">${track.title}</span>
          </div>
        </td>
        <td class="faint hidden md:table-cell queue-duration" style="text-align:right;">${track.duration}</td>
      </tr>
    `;

    idx++;
  }

  if (data.queue.length === 1) {
    tbElement.innerHTML += `
      <tr>
        <td colspan="3" class="muted queue-empty">
          Nothing else queued yet — the room is quiet, so add another song.
        </td>
      </tr>
    `;
  }
};

const updatePlayingNow = (data) => {
  console.log("Update playing now", data);

  const imgElement = document.getElementById("nowPlayingImg");
  const ttlElement = document.getElementById("nowPlayingTtl");
  const spnElement = document.getElementById("requestedBy");
  const divElement = document.getElementById("backgroundImg");
  const pctElement = document.getElementById("pcNowPlaying");
  const pcArtElement = document.getElementById("pcNowArt");
  const pcLinkElement = document.getElementById("pcNowLink");
  const webpageUrl = data.webpage_url || data.webpage || "#";

  imgElement.setAttribute("src", data.thumbnail);
  ttlElement.setAttribute("href", webpageUrl);
  ttlElement.textContent = data.title;
  pctElement.textContent = data.title;
  if (pcArtElement) pcArtElement.setAttribute("src", data.thumbnail);
  if (pcLinkElement) pcLinkElement.setAttribute("href", webpageUrl);
  spnElement.innerHTML = `on ${data.requester}'s request`;
  divElement.style.backgroundImage = `url('${data.thumbnail}')`;
  btnPlay = PAUSE_SVG;

  updatePlaylist(data);
};

const updateCallMembers = (data) => {
  console.log("Message received");

  const ulElement = document.getElementById("callMemberList");
  ulElement.innerHTML = "";
  for (const member of data.members.slice(0, 3)) {
    ulElement.innerHTML += `
      <li class="flex items-center mb-2">
        <img class="rounded-full w-12" src="${member.avatar}" />
        <h3 class="ms-4">${member.display_name}</h3>
      </li>
    `;
  }

  if (data.members.length == 0) {
    ulElement.innerHTML = `
      <li class="flex justify-center items-center italic h-full">No one on call!</li>
    `;
  } else if (data.members.length > 3) {
    ulElement.innerHTML += `
      <li class="italic">
        and ${data.members.length - 3} more.
      </li>
    `;
  }
};

const setPlaybackCtrlsEnabled = (flag) => {
  const playbackControls = [
    document.getElementById("buttonPlay"),
    document.getElementById("buttonSkip"),
    document.getElementById("buttonLoop"),
  ];

  for (const control of playbackControls) {
    control.classList.toggle("hover:opacity-75", flag);
    control.classList.toggle("opacity-75", !flag);
    control.classList.toggle("cursor-not-allowed", !flag);

    if (!flag) control.setAttribute("disabled", "true");
    else control.removeAttribute("disabled");
  }
};

const setLooping = (flag) => {
  console.log("Looping? ", flag);
  const btnLoop = document.getElementById("buttonLoop");
  btnLoop.classList.toggle("opacity-20", !flag);
  btnLoop.classList.toggle("opacity-100", flag);
  btnLoop.classList.toggle("hover:opacity-30", !flag);
  btnLoop.classList.toggle("hover:opacity-75", flag);
};

const setPlaying = (playing) => {
  const btnPlay = document.getElementById("buttonPlay");
  btnPlay.innerHTML = playing ? PAUSE_SVG : PLAY_SVG;
};

document.getElementById("buttonSkip").addEventListener("click", () => {
  socket.emit("playback_instruct_skip");
  setPlaybackCtrlsEnabled(false);
});

document.getElementById("buttonLoop").addEventListener("click", () => {
  socket.emit("playback_instruct_loop");
  setPlaybackCtrlsEnabled(false);
});

document.getElementById("buttonPlay").addEventListener("click", () => {
  socket.emit("playback_instruct_play");
  setPlaybackCtrlsEnabled(false);
});

document.getElementById("searchForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const formData = new FormData(e.target);
  const dataObjt = Object.fromEntries(formData.entries());
  e.target.elements["searchInput"].value = "";
  socket.emit("playback_track_request", { query: dataObjt.searchInput });
});

// Register socket listeners
// socket.on("stdout_message", log);
// socket.on("stderr_message", log);

socket.on("playing_track", updatePlayingNow);
socket.on("playlist_update", updatePlaylist);
socket.on("playback_stop", () => window.location.reload());
socket.on("playback_instruct_done", (data) => {
  setPlaybackCtrlsEnabled(true);
  if (data) setLooping(data.is_looping);
});
socket.on("playback_state", (state) => {
  console.log(state);
  if (state.hasOwnProperty("playing")) setPlaying(state.playing);
  if (state.hasOwnProperty("looping")) setLooping(state.looping);
});

// socket.onAny((event, ...args) => {
//   console.log(`Received event: ${event}`, args);
// });
// socket.on("call_list_update", updateCallMembers);
