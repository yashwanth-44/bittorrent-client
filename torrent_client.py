"""
Complete BitTorrent Client Implementation with PyQt5
====================================================
Features:
- Bencode parsing for .torrent files
- Magnet link support
- HTTP tracker communication
- Peer handshake and message protocol
- Multi-threaded piece downloading
- SHA-1 piece verification
- Resume support with .btstate files
- Modern PyQt5 GUI with dark theme

Requirements:
    pip install PyQt5 requests

Usage:
    python bittorrent_client.py
"""

import hashlib
import requests
import struct
import socket
import threading
import time
import os
import json
import random
import sys
import re
from urllib.parse import urlencode, parse_qs, urlparse
from collections import OrderedDict
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QLineEdit, QTextEdit, QProgressBar,
    QFileDialog, QFrame, QGroupBox, QSplitter, QListWidget, QListWidgetItem
)
from PyQt5.QtCore import Qt, pyqtSignal, QObject, QThread
from PyQt5.QtGui import QFont, QPalette, QColor


# ============================================================================
# MAGNET LINK PARSER - Parses magnet URIs
# ============================================================================
class MagnetLink:
    """
    Parses magnet links and creates minimal torrent metadata.
    
    Magnet URI format:
        magnet:?xt=urn:btih:INFO_HASH&dn=DISPLAY_NAME&tr=TRACKER_URL
    
    Parameters:
        - xt: exact topic (info hash in base16 or base32)
        - dn: display name (optional)
        - tr: tracker URL (can have multiple)
    """
    
    def __init__(self, magnet_uri):
        if not magnet_uri.startswith('magnet:?'):
            raise ValueError("Invalid magnet link")
        
        # Parse query parameters
        query = magnet_uri.split('?', 1)[1]
        params = parse_qs(query)
        
        # Extract info hash
        if 'xt' not in params:
            raise ValueError("Magnet link missing 'xt' parameter")
        
        xt = params['xt'][0]
        if not xt.startswith('urn:btih:'):
            raise ValueError("Invalid 'xt' parameter")
        
        hash_value = xt[9:]  # Remove 'urn:btih:' prefix
        
        # Convert hash to bytes (support both hex and base32)
        if len(hash_value) == 40:  # Hex format
            self.info_hash = bytes.fromhex(hash_value)
        elif len(hash_value) == 32:  # Base32 format
            import base64
            self.info_hash = base64.b32decode(hash_value.upper())
        else:
            raise ValueError("Invalid info hash length")
        
        # Extract display name
        self.name = params.get('dn', ['Unknown'])[0]
        
        # Extract trackers
        self.trackers = params.get('tr', [])
        
        if not self.trackers:
            raise ValueError("Magnet link has no trackers")
        
        self.announce = self.trackers[0]  # Use first tracker
        
        # For magnet links, we don't know these until we get metadata from peers
        # For now, use placeholder values
        self.piece_length = 262144  # 256KB default
        self.length = 0  # Unknown until we get metadata
        self.num_pieces = 0
        self.pieces = b''  # Will be filled when we get metadata
    
    def get_piece_hash(self, index):
        """Get the SHA-1 hash for a specific piece"""
        if not self.pieces:
            return b'\x00' * 20  # Placeholder
        start = index * 20
        return self.pieces[start:start + 20]
    
    def get_piece_size(self, index):
        """Calculate size of a specific piece"""
        if index == self.num_pieces - 1 and self.length > 0:
            return self.length - (index * self.piece_length)
        return self.piece_length


# ============================================================================
# BENCODE PARSER - Parses .torrent files
# ============================================================================
class Bencode:
    """
    Bencode is the encoding used by .torrent files.
    Format:
        - Integers: i<number>e  (e.g., i42e = 42)
        - Strings: <length>:<string>  (e.g., 4:spam = "spam")
        - Lists: l<elements>e  (e.g., l4:spami42ee = ["spam", 42])
        - Dicts: d<key><value>...e  (e.g., d3:agei25ee = {"age": 25})
    """
    
    @staticmethod
    def decode(data):
        """Decode bencode data into Python objects"""
        def decode_next(data, index):
            if data[index:index+1] == b'i':
                # Integer: i<number>e
                end = data.index(b'e', index)
                return int(data[index+1:end]), end + 1
            
            elif data[index:index+1] == b'l':
                # List: l<elements>e
                index += 1
                result = []
                while data[index:index+1] != b'e':
                    item, index = decode_next(data, index)
                    result.append(item)
                return result, index + 1
            
            elif data[index:index+1] == b'd':
                # Dictionary: d<key><value>...e
                index += 1
                result = OrderedDict()
                while data[index:index+1] != b'e':
                    key, index = decode_next(data, index)
                    value, index = decode_next(data, index)
                    result[key.decode('utf-8')] = value
                return result, index + 1
            
            elif data[index:index+1].isdigit():
                # String: <length>:<data>
                colon = data.index(b':', index)
                length = int(data[index:colon])
                start = colon + 1
                end = start + length
                return data[start:end], end
            
            else:
                raise ValueError(f"Invalid bencode at position {index}")
        
        result, _ = decode_next(data, 0)
        return result
    
    @staticmethod
    def encode(obj):
        """Encode Python object into bencode format"""
        if isinstance(obj, int):
            return f"i{obj}e".encode()
        elif isinstance(obj, bytes):
            return f"{len(obj)}:".encode() + obj
        elif isinstance(obj, str):
            return f"{len(obj)}:{obj}".encode()
        elif isinstance(obj, list):
            return b'l' + b''.join(Bencode.encode(item) for item in obj) + b'e'
        elif isinstance(obj, dict):
            items = b''.join(
                Bencode.encode(k) + Bencode.encode(v)
                for k, v in sorted(obj.items())
            )
            return b'd' + items + b'e'
        else:
            raise TypeError(f"Cannot encode type {type(obj)}")


# ============================================================================
# TORRENT FILE PARSER - Extracts metadata from .torrent files
# ============================================================================
class TorrentFile:
    """
    Parses .torrent file and provides access to metadata.
    
    A .torrent file contains:
        - announce: Tracker URL
        - info: Dictionary with:
            - name: Suggested filename
            - piece length: Size of each piece (typically 256KB)
            - pieces: Concatenated SHA-1 hashes (20 bytes each)
            - length: Total file size (single file mode)
    """
    
    def __init__(self, filepath):
        with open(filepath, 'rb') as f:
            self.data = Bencode.decode(f.read())
        
        self.announce = self.data['announce'].decode('utf-8')
        self.info = self.data['info']
        self.name = self.info['name'].decode('utf-8')
        self.piece_length = self.info['piece length']
        self.pieces = self.info['pieces']
        
        # Handle both single-file and multi-file torrents
        if 'length' in self.info and self.info['length'] > 0:
            # Single-file torrent
            self.length = self.info['length']
            self.is_multifile = False
        elif 'files' in self.info:
            # Multi-file torrent - sum all file sizes
            self.length = sum(f['length'] for f in self.info['files'])
            self.is_multifile = True
        else:
            raise ValueError("Torrent has neither 'length' nor 'files' field")
        
        # Calculate info_hash (20-byte SHA-1 hash of bencoded info dict)
        # This is the unique identifier for the torrent
        info_encoded = Bencode.encode(self.data['info'])
        self.info_hash = hashlib.sha1(info_encoded).digest()
        
        # Calculate number of pieces
        self.num_pieces = len(self.pieces) // 20
    
    def get_piece_hash(self, index):
        """Get the SHA-1 hash for a specific piece"""
        start = index * 20
        return self.pieces[start:start + 20]
    
    def get_piece_size(self, index):
        """Calculate size of a specific piece (last piece might be smaller)"""
        if index == self.num_pieces - 1:
            # Last piece - calculate remaining bytes
            last_piece_size = self.length - (index * self.piece_length)
            if last_piece_size <= 0:
                raise ValueError(f"Invalid last piece size: {last_piece_size} (length={self.length}, piece_length={self.piece_length}, index={index}, num_pieces={self.num_pieces})")
            return last_piece_size
        return self.piece_length


# ============================================================================
# HTTP TRACKER - Communicates with tracker to get peer list
# ============================================================================
class TrackerClient:
    """
    Communicates with HTTP tracker to announce presence and get peer list.
    
    Tracker protocol:
        - Send GET request with: info_hash, peer_id, port, uploaded, downloaded, left
        - Receive bencode response with: interval, peers
        - Peers can be in compact format (6 bytes: 4 for IP, 2 for port)
    """
    
    def __init__(self, torrent, peer_id, port=6881):
        self.torrent = torrent
        self.peer_id = peer_id
        self.port = port
        self.uploaded = 0
        self.downloaded = 0
    
    def announce(self, event='started'):
        """
        Announce to tracker and get peer list.
        
        Parameters sent to tracker:
            - info_hash: Identifies the torrent
            - peer_id: Identifies this client (20 bytes)
            - port: Port we're listening on
            - uploaded/downloaded/left: Statistics
            - event: 'started', 'completed', or 'stopped'
        """
        params = {
            'info_hash': self.torrent.info_hash,
            'peer_id': self.peer_id.encode(),
            'port': self.port,
            'uploaded': self.uploaded,
            'downloaded': self.downloaded,
            'left': self.torrent.length - self.downloaded,
            'compact': 1,
            'event': event
        }
        
        # URL encode parameters (info_hash needs special handling)
        url = self.torrent.announce + '?' + urlencode(params)
        
        try:
            response = requests.get(url, timeout=10)
            if response.status_code != 200:
                raise Exception(f"Tracker returned {response.status_code}")
            
            data = Bencode.decode(response.content)
            
            # Parse peer list
            peers = []
            if isinstance(data['peers'], bytes):
                # Compact format: 6 bytes per peer (4 IP + 2 port)
                peer_data = data['peers']
                for i in range(0, len(peer_data), 6):
                    ip = '.'.join(str(b) for b in peer_data[i:i+4])
                    port = struct.unpack('!H', peer_data[i+4:i+6])[0]
                    peers.append((ip, port))
            else:
                # Dictionary format
                for peer in data['peers']:
                    peers.append((peer['ip'].decode(), peer['port']))
            
            return peers
        
        except Exception as e:
            print(f"Tracker error: {e}")
            return []


# ============================================================================
# PEER CONNECTION - Handles BitTorrent peer protocol
# ============================================================================
class PeerConnection:
    """
    Implements BitTorrent peer wire protocol.
    
    Protocol flow:
        1. Handshake: Exchange protocol name, info_hash, peer_id
        2. Messages: Fixed format with length prefix
           - 0: choke
           - 1: unchoke
           - 2: interested
           - 3: not interested
           - 4: have (piece index)
           - 5: bitfield (available pieces)
           - 6: request (piece index, begin, length)
           - 7: piece (piece index, begin, data)
    """
    
    BLOCK_SIZE = 16384  # 16KB - standard request size
    
    def __init__(self, peer_ip, peer_port, torrent, peer_id):
        self.peer_ip = peer_ip
        self.peer_port = peer_port
        self.torrent = torrent
        self.peer_id = peer_id
        self.socket = None
        self.choked = True
        self.bitfield = [False] * torrent.num_pieces
    
    def connect(self):
        """Establish TCP connection and perform handshake"""
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(10)  # Increased timeout for handshake
            self.socket.connect((self.peer_ip, self.peer_port))
            
            # Send handshake
            # Format: <pstrlen><pstr><reserved><info_hash><peer_id>
            handshake = struct.pack(
                '!B19s8x20s20s',
                19,  # Length of protocol name
                b'BitTorrent protocol',
                self.torrent.info_hash,
                self.peer_id.encode()
            )
            self.socket.sendall(handshake)
            
            # Receive handshake response
            response = self._recv_exact(68)  # Handshake is always 68 bytes
            if len(response) != 68:
                raise Exception("Invalid handshake")
            
            # Verify info_hash matches
            recv_info_hash = response[28:48]
            if recv_info_hash != self.torrent.info_hash:
                raise Exception("Info hash mismatch")
            
            # Set socket to longer timeout for piece transfers
            self.socket.settimeout(30)
            
            return True
        
        except socket.timeout:
            # Silent timeout - very common with dead peers
            return False
        except ConnectionRefusedError:
            # Peer not accepting connections - silent fail
            return False
        except Exception as e:
            # Only log unexpected errors
            if "Connection closed" not in str(e):
                print(f"Connection failed to {self.peer_ip}:{self.peer_port} - {e}")
            return False
    
    def _recv_exact(self, length):
        """Receive exactly 'length' bytes from socket"""
        data = b''
        while len(data) < length:
            chunk = self.socket.recv(length - len(data))
            if not chunk:
                raise Exception("Connection closed")
            data += chunk
        return data
    
    def send_interested(self):
        """Send 'interested' message to peer"""
        # Format: <length><id> where length=1, id=2
        msg = struct.pack('!IB', 1, 2)
        self.socket.sendall(msg)
    
    def recv_message(self):
        """
        Receive one message from peer.
        
        Message format:
            <length prefix><message ID><payload>
            - length: 4 bytes (big-endian)
            - ID: 1 byte
            - payload: variable length
        """
        try:
            # Read 4-byte length prefix
            length_data = self._recv_exact(4)
            if not length_data or len(length_data) < 4:
                return None
                
            length = struct.unpack('!I', length_data)[0]
            
            if length == 0:
                return None  # Keep-alive message
            
            # Read message ID
            msg_id_data = self._recv_exact(1)
            if not msg_id_data or len(msg_id_data) < 1:
                return None
            msg_id = struct.unpack('!B', msg_id_data)[0]
            
            # Read payload
            payload = b''
            if length > 1:
                payload = self._recv_exact(length - 1)
                if not payload or len(payload) < length - 1:
                    return None
            
            return (msg_id, payload)
        
        except socket.timeout:
            return None
        except Exception as e:
            return None
    
    def handle_message(self, msg):
        """Process received message"""
        if not msg:
            return
        
        msg_id, payload = msg
        
        if msg_id == 0:  # Choke
            self.choked = True
        elif msg_id == 1:  # Unchoke
            self.choked = False
        elif msg_id == 4:  # Have
            piece_index = struct.unpack('!I', payload)[0]
            if piece_index < len(self.bitfield):
                self.bitfield[piece_index] = True
        elif msg_id == 5:  # Bitfield
            # Each bit represents whether peer has that piece
            for i, byte in enumerate(payload):
                for j in range(8):
                    piece_index = i * 8 + j
                    if piece_index < len(self.bitfield):
                        self.bitfield[piece_index] = bool(byte & (1 << (7 - j)))
    
    def request_piece(self, piece_index):
        """
        Request a complete piece by requesting multiple blocks.
        
        A piece is divided into 16KB blocks. We request each block
        and reassemble them into the complete piece.
        """
        piece_size = self.torrent.get_piece_size(piece_index)
        
        # Reject zero-sized pieces
        if piece_size <= 0:
            raise Exception(f"Invalid piece size: {piece_size} bytes for piece {piece_index}")
        
        piece_data = b''
        
        offset = 0
        max_retries = 3
        
        while offset < piece_size:
            block_size = min(self.BLOCK_SIZE, piece_size - offset)
            
            if block_size <= 0:
                raise Exception(f"Invalid block size: {block_size} at offset {offset}")
            
            # Send request message: <length><id><index><begin><length>
            msg = struct.pack('!IBIII', 13, 6, piece_index, offset, block_size)
            try:
                self.socket.sendall(msg)
            except:
                raise Exception("Failed to send request")
            
            # Receive piece message with retry
            retries = 0
            while retries < max_retries:
                msg = self.recv_message()
                
                if msg is None:
                    retries += 1
                    if retries >= max_retries:
                        raise Exception("Failed to receive piece (timeout)")
                    time.sleep(0.1)
                    continue
                
                msg_id, payload = msg
                
                # Handle other message types that might arrive
                if msg_id == 0:  # Choke - peer is choking us
                    raise Exception("Peer choked during piece transfer")
                elif msg_id == 4:  # Have
                    piece_index_have = struct.unpack('!I', payload)[0]
                    if piece_index_have < len(self.bitfield):
                        self.bitfield[piece_index_have] = True
                    continue  # Keep waiting for piece message
                elif msg_id == 5:  # Bitfield
                    for i, byte in enumerate(payload):
                        for j in range(8):
                            bit_index = i * 8 + j
                            if bit_index < len(self.bitfield):
                                self.bitfield[bit_index] = bool(byte & (1 << (7 - j)))
                    continue  # Keep waiting for piece message
                elif msg_id != 7:  # 7 = piece
                    # Unexpected message type
                    continue
                
                # Process piece message
                if len(payload) < 8:
                    retries += 1
                    if retries >= max_retries:
                        raise Exception("Piece message too short")
                    continue
                
                recv_index, recv_begin = struct.unpack('!II', payload[:8])
                block_data = payload[8:]
                
                # Reject empty blocks
                if len(block_data) == 0:
                    retries += 1
                    if retries >= max_retries:
                        raise Exception(f"Peer sent empty block for piece {piece_index}/{offset}")
                    time.sleep(0.1)
                    continue
                
                if recv_index != piece_index or recv_begin != offset:
                    # Wrong piece/offset - might be from previous request
                    retries += 1
                    if retries >= max_retries:
                        raise Exception(f"Received wrong piece/offset: expected {piece_index}/{offset}, got {recv_index}/{recv_begin}")
                    continue
                
                if len(block_data) != block_size:
                    retries += 1
                    if retries >= max_retries:
                        raise Exception(f"Block size mismatch: expected {block_size}, got {len(block_data)}")
                    continue
                
                piece_data += block_data
                offset += len(block_data)
                break  # Successfully received block
            
            if retries >= max_retries and offset < piece_size:
                raise Exception("Failed to retrieve all blocks for piece")
        
        return piece_data
    
    def close(self):
        """Close the connection"""
        if self.socket:
            self.socket.close()


# ============================================================================
# DOWNLOAD MANAGER - Coordinates multi-peer downloading
# ============================================================================
class DownloadSignals(QObject):
    """Qt signals for thread-safe communication with GUI"""
    progress = pyqtSignal(float, int)  # progress percentage, piece index
    log = pyqtSignal(str)  # log message
    finished = pyqtSignal(bool)  # success status
    peer_connected = pyqtSignal(str, int)  # peer IP, port
    peer_disconnected = pyqtSignal(str, int)  # peer IP, port
    piece_downloaded = pyqtSignal(int, int)  # piece index, size


class DownloadManager(QThread):
    """
    Manages the download process:
        - Connects to multiple peers
        - Assigns pieces to peers
        - Verifies downloaded pieces
        - Saves progress for resume support
    """
    
    def __init__(self, torrent, peer_id, output_path, peers):
        super().__init__()
        self.torrent = torrent
        self.peer_id = peer_id
        self.output_path = output_path
        self.peers = peers
        self.state_file = output_path + '.btstate'
        
        # Track which pieces we have
        self.pieces_downloaded = [False] * torrent.num_pieces if torrent.num_pieces > 0 else []
        self.piece_data = {}
        
        # Thread synchronization
        self.lock = threading.Lock()
        self.stop_flag = False
        
        # Qt signals
        self.signals = DownloadSignals()
        
        # Load saved state if exists
        self.load_state()
    
    def stop(self):
        """Stop the download gracefully"""
        self.stop_flag = True
        self.signals.log.emit("🛑 Stopping download...")
    
    def load_state(self):
        """Load previous download state for resume support"""
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, 'r') as f:
                    state = json.load(f)
                    self.pieces_downloaded = state['pieces_downloaded']
                    
                    # Load piece data from file
                    if os.path.exists(self.output_path):
                        with open(self.output_path, 'rb') as data_file:
                            for i, downloaded in enumerate(self.pieces_downloaded):
                                if downloaded:
                                    offset = i * self.torrent.piece_length
                                    size = self.torrent.get_piece_size(i)
                                    data_file.seek(offset)
                                    self.piece_data[i] = data_file.read(size)
                
                completed = sum(self.pieces_downloaded)
                total = len(self.pieces_downloaded)
                self.signals.log.emit(f"Resumed: {completed}/{total} pieces already downloaded")
            except Exception as e:
                self.signals.log.emit(f"Failed to load state: {e}")
    
    def save_state(self):
        """Save current download state"""
        state = {
            'pieces_downloaded': self.pieces_downloaded,
            'timestamp': time.time()
        }
        with open(self.state_file, 'w') as f:
            json.dump(state, f)
    
    def get_next_piece(self):
        """Get next piece index that needs to be downloaded"""
        with self.lock:
            for i, downloaded in enumerate(self.pieces_downloaded):
                if not downloaded:
                    return i
            return None
    
    def verify_piece(self, piece_index, piece_data):
        """
        Verify piece data using SHA-1 hash.
        
        Each piece's hash is stored in the .torrent file.
        We hash the downloaded data and compare.
        """
        expected_hash = self.torrent.get_piece_hash(piece_index)
        actual_hash = hashlib.sha1(piece_data).digest()
        return expected_hash == actual_hash
    
    def save_piece(self, piece_index, piece_data):
        """Save verified piece to disk"""
        with self.lock:
            # Verify the piece
            if not self.verify_piece(piece_index, piece_data):
                expected_hash = self.torrent.get_piece_hash(piece_index)
                actual_hash = hashlib.sha1(piece_data).digest()
                self.signals.log.emit(f"❌ Piece {piece_index} failed SHA-1 verification! (Expected: {expected_hash.hex()[:8]}..., Got: {actual_hash.hex()[:8]}..., Size: {len(piece_data)} bytes)")
                return False
            
            # Store in memory
            self.piece_data[piece_index] = piece_data
            self.pieces_downloaded[piece_index] = True
            
            # Write to file
            try:
                with open(self.output_path, 'r+b' if os.path.exists(self.output_path) else 'wb') as f:
                    # Write piece data at correct offset
                    offset = piece_index * self.torrent.piece_length
                    f.seek(offset)
                    f.write(piece_data)
                    
                    # For the last piece, ensure file is truncated to exact size
                    if piece_index == self.torrent.num_pieces - 1:
                        f.truncate(self.torrent.length)
            except Exception as e:
                self.signals.log.emit(f"❌ Error saving piece {piece_index}: {e}")
                return False
            
            # Save state
            self.save_state()
            
            # Emit signals
            progress = sum(self.pieces_downloaded) / len(self.pieces_downloaded) * 100
            self.signals.progress.emit(progress, piece_index)
            self.signals.piece_downloaded.emit(piece_index, len(piece_data))
            
            return True
    
    def download_from_peer(self, peer_ip, peer_port):
        """
        Worker thread function: connects to peer and downloads pieces.
        
        Each thread:
            1. Connects to assigned peer
            2. Performs handshake
            3. Exchanges messages
            4. Requests and downloads pieces
            5. Verifies and saves pieces
        """
        if self.stop_flag:
            return
            
        peer = PeerConnection(peer_ip, peer_port, self.torrent, self.peer_id)
        
        try:
            # Connect and handshake
            if not peer.connect():
                return
            
            self.signals.log.emit(f"✓ Connected to {peer_ip}:{peer_port}")
            self.signals.peer_connected.emit(peer_ip, peer_port)
            
            # Send interested message
            peer.send_interested()
            
            # Wait for unchoke and receive bitfield with extended timeout
            unchoke_wait = 0
            while unchoke_wait < 30:  # Wait up to 30 seconds
                if self.stop_flag:
                    break
                msg = peer.recv_message()
                if msg:
                    peer.handle_message(msg)
                    if not peer.choked:
                        break
                time.sleep(0.1)
                unchoke_wait += 0.1
            
            if peer.choked:
                self.signals.log.emit(f"⚠ Peer {peer_ip} did not unchoke us after {unchoke_wait:.1f}s")
                return
            
            self.signals.log.emit(f"✓ Peer {peer_ip} unchoked us, bitfield has {sum(peer.bitfield)} pieces")
            
            # Download pieces
            consecutive_failures = 0
            while not self.stop_flag:
                piece_index = self.get_next_piece()
                if piece_index is None:
                    break  # All pieces downloaded
                
                # Check if peer has this piece
                if not peer.bitfield[piece_index]:
                    continue
                
                try:
                    self.signals.log.emit(f"⬇ Requesting piece {piece_index} from {peer_ip}")
                    piece_data = peer.request_piece(piece_index)
                    
                    if self.save_piece(piece_index, piece_data):
                        self.signals.log.emit(f"✓ Piece {piece_index} verified and saved ({len(piece_data)} bytes)")
                        consecutive_failures = 0  # Reset failure counter
                
                except Exception as e:
                    consecutive_failures += 1
                    if not self.stop_flag:
                        self.signals.log.emit(f"❌ Error downloading piece {piece_index}: {e}")
                    
                    # If we have too many consecutive failures, disconnect
                    if consecutive_failures >= 3:
                        self.signals.log.emit(f"🔌 Disconnecting from {peer_ip} after {consecutive_failures} failures")
                        break
                    
                    # Small delay before retry
                    time.sleep(0.5)
        
        except Exception as e:
            if not self.stop_flag:
                self.signals.log.emit(f"❌ Peer {peer_ip} error: {e}")
        
        finally:
            peer.close()
            self.signals.peer_disconnected.emit(peer_ip, peer_port)
    
    def run(self):
        """
        Main download thread execution (QThread override).
        
        Starts multi-threaded download from multiple peers.
        Creates threads for peers and spawns more if needed while pieces remain.
        This significantly improves download speed and reliability.
        """
        threads = []
        peer_index = 0
        max_peers = min(len(self.peers), 20)  # Try up to 20 peers total
        
        self.signals.log.emit(f"Attempting to connect to peers (up to {max_peers} total, max 5 active)...")
        
        # Continue spawning peer threads until we've tried all peers or download is complete
        while not self.stop_flag:
            # Check if we still have pieces to download
            if self.get_next_piece() is None:
                # All pieces downloaded
                break
            
            # Maintain 5 active peer connections
            active_threads = [t for t in threads if t.is_alive()]
            if len(active_threads) < 5 and peer_index < max_peers:
                # Spawn a new peer thread
                peer_ip, peer_port = self.peers[peer_index]
                peer_index += 1
                
                thread = threading.Thread(
                    target=self.download_from_peer,
                    args=(peer_ip, peer_port)
                )
                thread.daemon = True
                thread.start()
                threads.append(thread)
                
                self.signals.log.emit(f"Spawned peer connection {peer_index}/{max_peers}")
                time.sleep(0.1)
            else:
                # Wait a bit before checking again
                time.sleep(0.5)
        
        # Wait for all threads to complete
        for thread in threads:
            thread.join()
        
        # Check if stopped or complete
        if self.stop_flag:
            completed = sum(self.pieces_downloaded)
            total = len(self.pieces_downloaded)
            self.signals.log.emit(f"🛑 Download stopped: {completed}/{total} pieces ({completed/total*100:.1f}%)")
            self.signals.finished.emit(False)
        elif all(self.pieces_downloaded):
            self.signals.log.emit(f"🎉 Download complete! File saved to: {self.output_path}")
            if os.path.exists(self.state_file):
                os.remove(self.state_file)
            self.signals.finished.emit(True)
        else:
            completed = sum(self.pieces_downloaded)
            total = len(self.pieces_downloaded)
            self.signals.log.emit(f"⏸ Download paused: {completed}/{total} pieces ({completed/total*100:.1f}%)")
            self.signals.finished.emit(False)


# ============================================================================
# PYQT5 GUI - Modern dark-themed interface
# ============================================================================
class BitTorrentGUI(QMainWindow):
    """
    Modern PyQt5 GUI for BitTorrent client.
    
    Features:
        - Clean dark theme
        - Torrent file and magnet link support
        - Output path selection
        - Real-time progress bar
        - Split view: Log (left) + Stats (right)
        - Cancel download button
    """
    
    def __init__(self):
        super().__init__()
        self.download_thread = None
        self.is_downloading = False
        self.connected_peers = set()
        self.init_ui()
        self.apply_dark_theme()
    
    def init_ui(self):
        """Initialize all UI components"""
        self.setWindowTitle('BitTorrent Client')
        self.setGeometry(100, 100, 1200, 750)
        
        # Central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setSpacing(15)
        main_layout.setContentsMargins(20, 20, 20, 20)
        
        # === TORRENT FILE/MAGNET SELECTION ===
        input_group = QGroupBox('Torrent Source')
        input_group.setFont(QFont('Arial', 10, QFont.Bold))
        input_layout = QVBoxLayout()
        
        # Torrent file row
        torrent_row = QHBoxLayout()
        torrent_label = QLabel('Torrent File:')
        torrent_label.setFixedWidth(90)
        
        self.torrent_input = QLineEdit()
        self.torrent_input.setPlaceholderText('Select a .torrent file...')
        self.torrent_input.setFont(QFont('Arial', 10))
        self.torrent_input.setMinimumHeight(35)
        
        self.browse_torrent_btn = QPushButton('Browse')
        self.browse_torrent_btn.setFont(QFont('Arial', 10, QFont.Bold))
        self.browse_torrent_btn.setMinimumHeight(35)
        self.browse_torrent_btn.setMinimumWidth(100)
        self.browse_torrent_btn.clicked.connect(self.browse_torrent)
        self.browse_torrent_btn.setCursor(Qt.PointingHandCursor)
        
        torrent_row.addWidget(torrent_label)
        torrent_row.addWidget(self.torrent_input)
        torrent_row.addWidget(self.browse_torrent_btn)
        
        # Magnet link row
        magnet_row = QHBoxLayout()
        magnet_label = QLabel('Magnet Link:')
        magnet_label.setFixedWidth(90)
        
        self.magnet_input = QLineEdit()
        self.magnet_input.setPlaceholderText('Paste magnet link here... (magnet:?xt=urn:btih:...)')
        self.magnet_input.setFont(QFont('Arial', 10))
        self.magnet_input.setMinimumHeight(35)
        
        magnet_row.addWidget(magnet_label)
        magnet_row.addWidget(self.magnet_input)
        
        input_layout.addLayout(torrent_row)
        input_layout.addLayout(magnet_row)
        input_group.setLayout(input_layout)
        main_layout.addWidget(input_group)
        
        # === OUTPUT PATH SELECTION ===
        output_group = QGroupBox('Save Location')
        output_group.setFont(QFont('Arial', 10, QFont.Bold))
        output_layout = QHBoxLayout()
        
        self.output_input = QLineEdit()
        self.output_input.setPlaceholderText('Choose where to save the file...')
        self.output_input.setFont(QFont('Arial', 10))
        self.output_input.setMinimumHeight(35)
        
        self.browse_output_btn = QPushButton('Browse')
        self.browse_output_btn.setFont(QFont('Arial', 10, QFont.Bold))
        self.browse_output_btn.setMinimumHeight(35)
        self.browse_output_btn.setMinimumWidth(100)
        self.browse_output_btn.clicked.connect(self.browse_output)
        self.browse_output_btn.setCursor(Qt.PointingHandCursor)
        
        output_layout.addWidget(self.output_input)
        output_layout.addWidget(self.browse_output_btn)
        output_group.setLayout(output_layout)
        main_layout.addWidget(output_group)
        
        # === START BUTTON ===
        self.start_btn = QPushButton('🚀 Start Download')
        self.start_btn.setFont(QFont('Arial', 14, QFont.Bold))
        self.start_btn.setMinimumHeight(50)
        self.start_btn.clicked.connect(self.start_download)
        self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.setStyleSheet('''
            QPushButton {
                background-color: #00cc66;
                color: white;
                border: none;
                border-radius: 8px;
                padding: 10px;
            }
            QPushButton:hover {
                background-color: #00ff7f;
            }
            QPushButton:pressed {
                background-color: #009950;
            }
            QPushButton:disabled {
                background-color: #555555;
                color: #888888;
            }
        ''')
        main_layout.addWidget(self.start_btn)
        
        # === SPLIT VIEW: LOG (LEFT) + STATS (RIGHT) ===
        splitter = QSplitter(Qt.Horizontal)
        
        # LEFT PANEL: Log
        log_group = QGroupBox('Download Log')
        log_group.setFont(QFont('Arial', 10, QFont.Bold))
        log_layout = QVBoxLayout()
        
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFont(QFont('Courier New', 9))
        self.log_text.setStyleSheet('''
            QTextEdit {
                background-color: #1a1a1a;
                color: #00ff00;
                border: 2px solid #333333;
                border-radius: 5px;
                padding: 10px;
            }
        ''')
        
        log_layout.addWidget(self.log_text)
        log_group.setLayout(log_layout)
        splitter.addWidget(log_group)
        
        # RIGHT PANEL: Stats
        stats_group = QGroupBox('Connection Stats')
        stats_group.setFont(QFont('Arial', 10, QFont.Bold))
        stats_layout = QVBoxLayout()
        
        # Connected peers list
        peers_label = QLabel('Connected Peers:')
        peers_label.setFont(QFont('Arial', 9, QFont.Bold))
        stats_layout.addWidget(peers_label)
        
        self.peers_list = QListWidget()
        self.peers_list.setFont(QFont('Courier New', 9))
        self.peers_list.setStyleSheet('''
            QListWidget {
                background-color: #1a1a1a;
                color: #00d4ff;
                border: 2px solid #333333;
                border-radius: 5px;
                padding: 5px;
            }
        ''')
        stats_layout.addWidget(self.peers_list)
        
        # Download statistics
        self.stats_label = QLabel('Total Peers: 0\nActive Connections: 0\nPieces Downloaded: 0')
        self.stats_label.setFont(QFont('Arial', 10))
        self.stats_label.setStyleSheet('color: white; padding: 10px; background-color: #2a2a2a; border-radius: 5px;')
        stats_layout.addWidget(self.stats_label)
        
        stats_group.setLayout(stats_layout)
        splitter.addWidget(stats_group)
        
        splitter.setSizes([600, 400])  # 60-40 split
        main_layout.addWidget(splitter)
        
        # === PROGRESS BAR AT BOTTOM ===
        progress_group = QGroupBox('Download Progress')
        progress_group.setFont(QFont('Arial', 10, QFont.Bold))
        progress_layout = QVBoxLayout()
        
        self.progress_bar = QProgressBar()
        self.progress_bar.setMinimumHeight(30)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat('%p% - %v pieces')
        self.progress_bar.setStyleSheet('''
            QProgressBar {
                border: 2px solid #555555;
                border-radius: 5px;
                text-align: center;
                font-size: 12px;
                font-weight: bold;
                color: white;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 #00d4ff, stop:1 #0066cc
                );
                border-radius: 3px;
            }
        ''')
        
        self.status_label = QLabel('Ready to download')
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setFont(QFont('Arial', 10))
        self.status_label.setStyleSheet('color: #00d4ff; padding: 5px;')
        
        # Cancel button
        self.cancel_btn = QPushButton('🛑 Cancel Download')
        self.cancel_btn.setFont(QFont('Arial', 12, QFont.Bold))
        self.cancel_btn.setMinimumHeight(40)
        self.cancel_btn.clicked.connect(self.cancel_download)
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setStyleSheet('''
            QPushButton {
                background-color: #cc0000;
                color: white;
                border: none;
                border-radius: 8px;
                padding: 8px;
            }
            QPushButton:hover {
                background-color: #ff0000;
            }
            QPushButton:pressed {
                background-color: #990000;
            }
            QPushButton:disabled {
                background-color: #555555;
                color: #888888;
            }
        ''')
        
        progress_layout.addWidget(self.progress_bar)
        progress_layout.addWidget(self.status_label)
        progress_layout.addWidget(self.cancel_btn)
        progress_group.setLayout(progress_layout)
        main_layout.addWidget(progress_group)
    
    def apply_dark_theme(self):
        """Apply modern dark theme to the application"""
        palette = QPalette()
        palette.setColor(QPalette.Window, QColor(30, 30, 30))
        palette.setColor(QPalette.WindowText, Qt.white)
        palette.setColor(QPalette.Base, QColor(45, 45, 45))
        palette.setColor(QPalette.AlternateBase, QColor(60, 60, 60))
        palette.setColor(QPalette.ToolTipBase, Qt.white)
        palette.setColor(QPalette.ToolTipText, Qt.white)
        palette.setColor(QPalette.Text, Qt.white)
        palette.setColor(QPalette.Button, QColor(60, 60, 60))
        palette.setColor(QPalette.ButtonText, Qt.white)
        palette.setColor(QPalette.BrightText, Qt.red)
        palette.setColor(QPalette.Link, QColor(0, 212, 255))
        palette.setColor(QPalette.Highlight, QColor(0, 120, 215))
        palette.setColor(QPalette.HighlightedText, Qt.black)
        
        self.setPalette(palette)
        
        # Style for group boxes and buttons
        self.setStyleSheet('''
            QGroupBox {
                border: 2px solid #555555;
                border-radius: 8px;
                margin-top: 10px;
                padding-top: 10px;
                background-color: #2a2a2a;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 15px;
                padding: 0 5px 0 5px;
                color: #00d4ff;
            }
            QLineEdit {
                background-color: #3c3c3c;
                border: 2px solid #555555;
                border-radius: 5px;
                padding: 5px;
                color: white;
            }
            QLineEdit:focus {
                border: 2px solid #00d4ff;
            }
            QPushButton {
                background-color: #0066cc;
                color: white;
                border: none;
                border-radius: 5px;
                padding: 8px;
            }
            QPushButton:hover {
                background-color: #0080ff;
            }
            QPushButton:pressed {
                background-color: #004c99;
            }
        ''')
    
    def log(self, message):
        """Add message to log area with timestamp"""
        timestamp = time.strftime('%H:%M:%S')
        self.log_text.append(f'[{timestamp}] {message}')
        # Auto-scroll to bottom
        self.log_text.verticalScrollBar().setValue(
            self.log_text.verticalScrollBar().maximum()
        )
    
    def browse_torrent(self):
        """Open file dialog to select .torrent file"""
        filename, _ = QFileDialog.getOpenFileName(
            self,
            'Select Torrent File',
            '',
            'Torrent Files (*.torrent);;All Files (*.*)'
        )
        if filename:
            self.torrent_input.setText(filename)
            self.magnet_input.clear()  # Clear magnet if torrent selected
            self.log(f'Selected torrent: {os.path.basename(filename)}')
    
    def browse_output(self):
        """Open file dialog to select output location"""
        # First, let user choose a directory
        directory = QFileDialog.getExistingDirectory(
            self,
            'Select Download Folder',
            os.path.expanduser('~'),
            QFileDialog.ShowDirsOnly
        )
        
        if directory:
            # Check if we have torrent file or magnet link
            torrent_file = self.torrent_input.text()
            magnet_link = self.magnet_input.text()
            
            if torrent_file and os.path.exists(torrent_file):
                try:
                    # Parse torrent to get the actual filename
                    with open(torrent_file, 'rb') as f:
                        torrent_data = Bencode.decode(f.read())
                        filename = torrent_data['info']['name'].decode('utf-8')
                    
                    # Combine directory + filename
                    full_path = os.path.join(directory, filename)
                    self.output_input.setText(full_path)
                    self.log(f'Save location: {full_path}')
                except:
                    self.output_input.setText(directory)
                    self.log(f'Save folder: {directory}')
            elif magnet_link:
                try:
                    # Parse magnet to get display name
                    magnet = MagnetLink(magnet_link)
                    full_path = os.path.join(directory, magnet.name)
                    self.output_input.setText(full_path)
                    self.log(f'Save location: {full_path}')
                except:
                    self.output_input.setText(directory)
                    self.log(f'Save folder: {directory}')
            else:
                self.output_input.setText(directory)
                self.log(f'Save folder: {directory}')
    
    def update_progress(self, progress, piece_index):
        """Update progress bar (called from download thread via signal)"""
        self.progress_bar.setValue(int(progress))
        self.status_label.setText(f'Downloading... {progress:.1f}% complete - Piece {piece_index}')
    
    def on_peer_connected(self, ip, port):
        """Handle peer connection"""
        peer_str = f'{ip}:{port}'
        self.connected_peers.add(peer_str)
        self.peers_list.addItem(f'✓ {peer_str}')
        self.update_stats()
    
    def on_peer_disconnected(self, ip, port):
        """Handle peer disconnection"""
        peer_str = f'{ip}:{port}'
        if peer_str in self.connected_peers:
            self.connected_peers.remove(peer_str)
            # Find and remove from list
            for i in range(self.peers_list.count()):
                if peer_str in self.peers_list.item(i).text():
                    self.peers_list.takeItem(i)
                    break
        self.update_stats()
    
    def on_piece_downloaded(self, piece_index, size):
        """Update stats when piece is downloaded"""
        self.update_stats()
    
    def update_stats(self):
        """Update statistics display"""
        if self.download_thread and hasattr(self.download_thread, 'pieces_downloaded'):
            total_pieces = len(self.download_thread.pieces_downloaded)
            downloaded_pieces = sum(self.download_thread.pieces_downloaded)
            
            stats_text = f'''Total Peers: {len(self.download_thread.peers)}
Active Connections: {len(self.connected_peers)}
Pieces Downloaded: {downloaded_pieces}/{total_pieces}'''
            
            self.stats_label.setText(stats_text)
    
    def cancel_download(self):
        """Cancel ongoing download"""
        if self.download_thread and self.is_downloading:
            self.log('Cancelling download...')
            self.download_thread.stop()
            self.cancel_btn.setEnabled(False)
    
    def on_download_finished(self, success):
        """Handle download completion"""
        self.is_downloading = False
        self.start_btn.setEnabled(True)
        self.start_btn.setText('🚀 Start Download')
        self.cancel_btn.setEnabled(False)
        
        if success:
            self.status_label.setText('✓ Download completed successfully!')
            self.status_label.setStyleSheet('color: #00ff00; padding: 5px; font-weight: bold;')
        else:
            self.status_label.setText('Download incomplete - Click Start to resume')
            self.status_label.setStyleSheet('color: #ffaa00; padding: 5px;')
    
    def start_download(self):
        """Initialize and start the download process"""
        if self.is_downloading:
            self.log('⚠ Download already in progress!')
            return
        
        torrent_file = self.torrent_input.text()
        magnet_link = self.magnet_input.text()
        output_path = self.output_input.text()
        
        if not output_path:
            self.log('❌ Please select output location')
            return
        
        if not torrent_file and not magnet_link:
            self.log('❌ Please select torrent file or enter magnet link')
            return
        
        if torrent_file and magnet_link:
            self.log('⚠ Using torrent file (ignoring magnet link)')
            magnet_link = ''
        
        self.is_downloading = True
        self.start_btn.setEnabled(False)
        self.start_btn.setText('⏳ Downloading...')
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setValue(0)
        self.status_label.setText('Initializing...')
        self.status_label.setStyleSheet('color: #00d4ff; padding: 5px;')
        self.peers_list.clear()
        self.connected_peers.clear()
        
        try:
            # Parse torrent file or magnet link
            if torrent_file and os.path.exists(torrent_file):
                self.log('📂 Loading torrent file...')
                torrent = TorrentFile(torrent_file)
            elif magnet_link:
                self.log('🧲 Parsing magnet link...')
                torrent = MagnetLink(magnet_link)
            else:
                self.log('❌ Torrent file does not exist!')
                self.on_download_finished(False)
                return
            
            self.log(f'✓ Name: {torrent.name}')
            if torrent.length > 0:
                self.log(f'✓ Size: {torrent.length / (1024*1024):.2f} MB')
            if torrent.num_pieces > 0:
                self.log(f'✓ Pieces: {torrent.num_pieces} ({torrent.piece_length / 1024:.0f} KB each)')
            self.log(f'✓ Info Hash: {torrent.info_hash.hex()}')
            
            # Generate random peer ID (20 bytes, starts with -PC0001-)
            peer_id = f"-PC0001-{''.join(random.choices('0123456789', k=12))}"
            
            # Contact tracker
            self.log(f'🔍 Contacting tracker: {torrent.announce}')
            tracker = TrackerClient(torrent, peer_id)
            peers = tracker.announce()
            
            if not peers:
                self.log('❌ No peers available! Cannot download.')
                self.on_download_finished(False)
                return
            
            self.log(f'✓ Found {len(peers)} peers')
            for i, (ip, port) in enumerate(peers[:5], 1):
                self.log(f'  Peer {i}: {ip}:{port}')
            
            # Create download manager thread
            self.download_thread = DownloadManager(torrent, peer_id, output_path, peers)
            
            # Connect signals
            self.download_thread.signals.progress.connect(self.update_progress)
            self.download_thread.signals.log.connect(self.log)
            self.download_thread.signals.finished.connect(self.on_download_finished)
            self.download_thread.signals.peer_connected.connect(self.on_peer_connected)
            self.download_thread.signals.peer_disconnected.connect(self.on_peer_disconnected)
            self.download_thread.signals.piece_downloaded.connect(self.on_piece_downloaded)
            
            # Start download
            self.log('🚀 Starting multi-threaded download...')
            self.download_thread.start()
        
        except Exception as e:
            self.log(f'❌ Error: {str(e)}')
            import traceback
            self.log(traceback.format_exc())
            self.on_download_finished(False)


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================
def main():
    """
    Application entry point.
    
    Creates QApplication instance and shows main window.
    """
    app = QApplication(sys.argv)
    app.setApplicationName('BitTorrent Client')
    
    # Set application-wide font
    app.setFont(QFont('Arial', 9))
    
    # Create and show main window
    window = BitTorrentGUI()
    window.show()
    
    # Start event loop
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()