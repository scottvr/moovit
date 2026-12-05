import os
import struct

def analyze_mp4(filepath):
    try:
        with open(filepath, 'rb') as f:
            # Read enough to see the first two atoms
            data = f.read(100)
            if len(data) < 16:
                return "Too Small"
            
            # Parse first atom
            size1, name1 = struct.unpack('>I4s', data[0:8])
            name1 = name1.decode('ascii', errors='ignore')
            
            # Parse second atom
            size2, name2 = struct.unpack('>I4s', data[size1:size1+8])
            name2 = name2.decode('ascii', errors='ignore')
            
            if name1 == 'moov' or name2 == 'moov':
                return "FASTSTART (moov at front)"
            else:
                return "STANDARD (moov at end) <-- Perfect Candidate"
    except Exception:
        return "Invalid/Error"

# Scan the current directory
for file in os.listdir('.'):
    if file.lower().endswith(('.mp4', '.mov')):
        print(f"{file}: {analyze_mp4(file)}")
