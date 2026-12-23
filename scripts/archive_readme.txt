WRFCoin public station archive

What this is
  Weather readings that station owners allowed to be kept in public for good, day by day. Every reading was also
  recorded on the WRFCoin chain. A station is shown by a code such as st_0123456789ab, never by a name.
  People can still link a code to its owner.

How the files belong together
  Every file is named by its address, which is made from its content (see "Check a file").
  newest.json   names the newest index and this text. It is the only file that changes.
  index         one entry for each day, named station-days-YYYY-MM-DD.json, and this text, named README.txt.
  day's list    for each day: which file holds which station.
  file          the readings of one or more stations for that day. Each file is at most 1 MiB (1048576 bytes).
  Lists and files are JSON in ASCII, with sorted keys, no spaces and one line end at the end.
  Stations are sorted by code. A station too large for one file goes on in the next one.
  Older days may have another form: a list of files with one station each.

Which chain
  chainId, networkId   the network, for example 888 and testnet
  genesisHash          the hash of block 1. It tells two networks with the same id apart.
  firstBlock, lastBlock   height and hash of the first and last block of the day

What a day is
  A UTC day, from 00:00:00 up to but not including 00:00:00 of the next day. A reading belongs to the day in which
  its BLOCK was made. The time in the reading itself can be a little earlier, also on the day before.

What a reading is
  A row of eight values, in the order given in "fields". null means that nothing usable was recorded.
  height            the block that holds the reading
  observedAt        the time given with the reading, in seconds since 1970-01-01 00:00:00 UTC
  temperatureC      air temperature, degrees Celsius
  humidityPct       relative humidity, percent
  pressureHpa       air pressure, hectopascal. Some stations send the pressure at their own height, others one that
                    is already reduced to sea level. The file does not say which.
  windSpeedMs       wind speed, metres per second
  precipitationMm   rain, millimetres, as the station sent it. The file does not say over which time, and stations
                    differ, so do not add these numbers up.
  dewpointC         dew point, degrees Celsius
  The values are what the stations sent. Nobody corrected them, and some may be wrong.

Check a file
  1. Take the SHA-256 of the file's bytes: 32 bytes.
  2. Put the four bytes 01 55 12 20 (hexadecimal) in front of them.
  3. Write the 36 bytes in base32 (RFC 4648), in small letters and without "=" at the end, and put a "b" in front.
  The result is the file's address (a CIDv1, raw, SHA-256). If it is not the name of the file, the file was changed.

Check a station against the chain
  Ask a WRFCoin server, best your own, for the station's public history from firstBlock to lastBlock:
    /api/public/station-history/CODE?fromHeight=FIRST&toHeight=LAST
  One answer covers only a part of the day. Ask again with "after" and "offset" from "next" until "next" is null.
  The rows must be the same, and so must the hashes of block 1, firstBlock and lastBlock. The tool archive_days.py in
  https://github.com/wrfcoin/storage-providers does this. One server alone can leave a reading out without anybody
  noticing; ask a second one to be sure.

What can change
  Files never change. If a station has to be taken off this server, its days are built again without it. The old
  addresses of those days then end here, and the other stations have new ones. Copies that others hold stay as they are.

Licence
  NOT DECIDED YET.
