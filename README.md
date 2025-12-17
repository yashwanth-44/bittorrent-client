# BitTorrent Client

A fully-featured BitTorrent client implementation in Python with a modern PyQt5 GUI. This project demonstrates practical knowledge of distributed systems, network protocols, and multi-threaded programming.

## Features

### Core Functionality
- **Bencode Parsing**: Full implementation of BitTorrent's encoding format used in `.torrent` files
- **Magnet Link Support**: Download from magnet URIs without requiring `.torrent` files
- **HTTP Tracker Communication**: Direct protocol implementation for peer discovery
- **BitTorrent Peer Protocol**: Complete handshake, message handling, and piece exchange
- **Multi-threaded Downloading**: Simultaneous connections to multiple peers for optimal throughput
- **SHA-1 Verification**: Cryptographic verification of all downloaded pieces
- **Resume Support**: Save/restore download state for interrupted transfers
- **Modern GUI**: Dark-themed PyQt5 interface with real-time statistics

### Technical Highlights
- Zero external dependencies beyond PyQt5 and requests
- Implements RFC 5881 (The BitTorrent Protocol Specification)
- Efficient block-level piece assembly (16KB blocks)
- Robust peer connection management with automatic failover
- Thread-safe download state management using locks

## Installation

### Requirements
- Python 3.7+
- PyQt5
- requests

### Setup

```bash
# Clone or navigate to the project directory
cd bittorrent-client

# Install dependencies
pip install PyQt5 requests

# Run the client
python torrent_client.py
```

## Usage

### Starting a Download

1. **From Torrent File**:
   - Click "Browse" under "Torrent Source"
   - Select a `.torrent` file
   - Click "Browse" under "Save Location" to choose output directory
   - Click "Start Download"

2. **From Magnet Link**:
   - Paste a magnet URI in the "Magnet Link" field
   - Example: `magnet:?xt=urn:btih:abc123...&dn=filename&tr=http://tracker.com:8080/announce`
   - Click "Browse" to select save location
   - Click "Start Download"

### During Download

- **Progress Bar**: Shows percentage complete and pieces downloaded
- **Connection Stats**: Real-time display of connected peers
- **Download Log**: Timestamped events and status messages
- **Resume**: The client automatically saves progress; restart to resume

### Advanced Features

- **Multi-peer Connection**: Automatically maintains 5 simultaneous peer connections
- **Adaptive Retry**: Handles peer timeouts and connection failures gracefully
- **Piece Verification**: Validates each piece against SHA-1 hash before saving

## Architecture

### Module Overview

#### `Bencode` - Encoding/Decoding
```python
# Bencode format (used in .torrent files):
# Integers:   i42e         → 42
# Strings:    4:spam       → "spam"
# Lists:      l4:spami42ee → ["spam", 42]
# Dicts:      d3:agei25ee  → {"age": 25}
```
Handles recursive parsing of arbitrary BitTorrent metadata.

#### `TorrentFile` - Metadata Extraction
- Parses `.torrent` files using Bencode
- Extracts info hash (SHA-1 of encoded info dictionary)
- Calculates piece count and manages piece hashes
- Supports both single-file and multi-file torrents

#### `MagnetLink` - Magnet URI Parser
- Extracts info hash from magnet URIs (base16 or base32)
- Parses tracker URLs and display names
- Provides compatibility layer with TorrentFile interface

#### `TrackerClient` - Peer Discovery
- Implements tracker announce protocol
- Sends peer statistics (uploaded/downloaded/left)
- Receives compact-format peer list (6 bytes per peer)
- Handles multiple announce events (started, completed, stopped)

#### `PeerConnection` - Wire Protocol
Implements the BitTorrent peer protocol:
- **Handshake**: 68-byte protocol negotiation with SHA-1 verification
- **Messages**: Variable-length messages with type IDs:
  - `0-1`: Choke/unchoke (flow control)
  - `2-3`: Interested/not interested (intent signaling)
  - `4-5`: Have/bitfield (piece availability)
  - `6-7`: Request/piece (data transfer)
- **Block Assembly**: Requests 16KB blocks, reassembles into pieces

#### `DownloadManager` - Orchestration
- Coordinates multi-threaded peer connections
- Implements piece assignment strategy
- Manages SHA-1 verification pipeline
- Saves verified pieces to disk with proper offsets
- Persists download state to `.btstate` files for resume support
- Emits Qt signals for GUI updates

#### `BitTorrentGUI` - User Interface
- PyQt5-based interface with dark theme
- Split-pane layout: download log + connection statistics
- Real-time progress visualization
- Peer connection monitoring
- Thread-safe signal/slot communication

## Technical Details

### Key Algorithms

**Piece Verification Pipeline**:
1. Request piece data as multiple 16KB blocks
2. Reassemble blocks in order
3. Compute SHA-1 hash of complete piece
4. Compare against hash from `.torrent` file
5. If valid, write to disk at offset `piece_index * piece_length`

**Peer Connection Management**:
1. Spawn threads for peer connections (max 5 active)
2. Perform handshake with info hash verification
3. Send interested message
4. Wait for unchoke (prevents wasting bandwidth)
5. Download available pieces from peer
6. Gracefully handle disconnections with retry logic

**State Persistence**:
- Download state saved to `{filename}.btstate` (JSON)
- On resume, load completed pieces list
- Skip already-downloaded pieces
- Maintain file integrity with proper seek/truncate

### Performance Considerations

- **Multi-threading**: 5 concurrent peers significantly improves throughput
- **Block Size**: 16KB blocks balance request granularity vs. overhead
- **Timeout Handling**: 10s connection timeout, 30s piece timeout, prevents hang-ups
- **Memory Efficiency**: Pieces streamed to disk, not accumulated in memory

### Limitations & Future Work

- **Single-file Priority**: Multi-file torrents treated as sequential
- **DHT**: No Distributed Hash Table (DHT) for peer discovery
- **UPnP**: No automatic port mapping
- **Encryption**: No protocol encryption (PE)
- **Speed Optimization**: Could implement optimal piece selection algorithm
- **Bandwidth Limiting**: No upload/download rate limiting

## Example Workflow

```python
# Manual usage (programmatic)
from torrent_client import TorrentFile, TrackerClient, DownloadManager

# Load torrent
torrent = TorrentFile('ubuntu-22.04.iso.torrent')
print(f"Downloading: {torrent.name}")
print(f"Size: {torrent.length / (1024**3):.2f} GB")
print(f"Pieces: {torrent.num_pieces}")

# Get peers from tracker
peer_id = "-PC0001-123456789012"
tracker = TrackerClient(torrent, peer_id)
peers = tracker.announce()

# Start download
manager = DownloadManager(torrent, peer_id, "ubuntu.iso", peers)
manager.run()  # Run in thread or use Qt signals
```

## Educational Value

This project covers essential topics for systems and networking courses:

1. **Protocol Implementation**: Full implementation of RFC-specified protocol
2. **Distributed Systems**: Multi-peer coordination, state management, failure handling
3. **Network Programming**: Socket programming, TCP/IP, handshakes, data serialization
4. **Cryptography**: SHA-1 hashing for integrity verification
5. **Concurrency**: Thread synchronization, race condition prevention with locks
6. **GUI Programming**: Qt framework, signal/slot architecture, thread safety
7. **Data Structures**: Parsing complex nested data formats (Bencode)

## References

- [BitTorrent Specification (RFC 5881)](https://www.bittorrent.org/beps/bep_0003.html)
- [Magnet URI Scheme (RFC 6925)](https://www.rfc-editor.org/rfc/rfc6925)
- [Bencode Specification](http://www.bittorrent.org/beps/bep_0003.html#file-structure)
- [BitTorrent Tracker Protocol](http://www.bittorrent.org/beps/bep_0003.html#tracker-info-file)

---
Created as an educational implementation of BitTorrent protocol

---

**Note**: This client is for educational and personal use only. Respect copyright laws and only download content you have permission to distribute.
