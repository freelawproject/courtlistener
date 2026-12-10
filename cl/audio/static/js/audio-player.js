// Starts the jPlayer audio player that includes/audio_player.html renders,
// with its playback speed bar. The template puts the MP3 URL and the Flash
// fallback path on the player element.
$(document).ready(function () {
  var player = $("#jquery_jplayer_1");
  if (!player.length) {
    return;
  }
  var speedBar = $('.jp-speed-bar');
  var speedBarValue = $('.jp-speed-bar-value');

  // Define min/max speed for the bar
  var minSpeed = 0.5;
  var maxSpeed = 2.0;

  player.jPlayer({
    ready: function (event) {
      // The title isn't passed: jPlayer would insert it as HTML, so the
      // template writes it into .jp-title already escaped.
      $(this).jPlayer("setMedia", {
        mp3: player.data("mp3-url")
      });
      // Set initial speed bar position
      updateSpeedBar(event.jPlayer.options.playbackRate);
    },
    swfPath: player.data("swf-path"),
    supplied: "mp3",
    cssSelectorAncestor: "#jp_container_1",
    useStateClassSkin: true,
    autoBlur: false,
    smoothPlayBar: true,
    keyEnabled: true,
    remainingDuration: true,
    toggleDuration: true,
    playbackRate: 1.0,
    defaultPlaybackRate: 1.0
  });

  // Function to update speed bar position and display text
  function updateSpeedBar(currentSpeed) {
      var percentage = (currentSpeed - minSpeed) / (maxSpeed - minSpeed);
      // Clamp percentage between 0 and 1
      percentage = Math.max(0, Math.min(1, percentage));
      speedBarValue.css('width', (percentage * 100) + '%');

      // Update the speed display text
      // Format to one decimal place and add 'x'
      $('#jp-speed-display').text(currentSpeed.toFixed(1) + 'x');
  }

  // Speed bar click/drag handler
  speedBar.on('click', function(e) {
    var $this = $(this);
    var offset = $this.offset();
    var x = e.pageX - offset.left;
    var barWidth = $this.width();
    var percentage = x / barWidth;
    var newSpeed = minSpeed + percentage * (maxSpeed - minSpeed);
    // Clamp speed
    newSpeed = Math.max(minSpeed, Math.min(maxSpeed, newSpeed));

    player.jPlayer("playbackRate", newSpeed);
    // updateSpeedBar is called via the ratechange event below
  });

  // Update speed bar if playback rate changes
  player.bind($.jPlayer.event.ratechange, function(event) {
     updateSpeedBar(event.jPlayer.options.playbackRate);
  });

});
