Drop trending gaming background audio tracks (.mp3 or .wav) into this folder.

When running the Gaming pipeline (--mode gaming or auto-detected gaming streams/VODs),
ClipFarm will automatically pick a track, loop it seamlessly with -stream_loop -1,
scale it to volume=0.05 (5%), and mix it using amix=inputs=2:duration=first:normalize=0.

This ensures the main streamer voice, shouts, and game sound effects stay at 100% full volume
without being lowered, while giving clips a modern, high-energy viral background bed.
