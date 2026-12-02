"""Add one load command to the isolated copy; never patch the installed app."""
from pathlib import Path
import struct
from lab_paths import LAB_ROOT

def embed(path: Path):
    assert path.resolve().is_relative_to(LAB_ROOT.resolve())
    data=bytearray(path.read_bytes())
    assert struct.unpack_from('>I',data)[0]==0xcafebabe
    count=struct.unpack_from('>I',data,4)[0]
    name=b'@executable_path/../Frameworks/libNativeProbe.dylib\0'
    length=(24+len(name)+7)//8*8
    command=struct.pack('<IIIIII',0xc,length,24,0,0,0)+name
    command+=bytes(length-len(command))
    for index in range(count):
        _,_,offset,size,_=struct.unpack_from('>IIIII',data,8+20*index)
        assert struct.unpack_from('<I',data,offset)[0]==0xfeedfacf
        ncmds,cmdsize=struct.unpack_from('<II',data,offset+16)
        cursor=offset+32
        first_section=size
        found=False
        for _ in range(ncmds):
            kind,n=struct.unpack_from('<II',data,cursor)
            if kind==0xc:
                str_offset=struct.unpack_from('<I',data,cursor+8)[0]
                found|=data[cursor+str_offset:cursor+n].split(b'\0',1)[0]==name[:-1]
            if kind==0x19:
                nsects=struct.unpack_from('<I',data,cursor+64)[0]
                for j in range(nsects):
                    section_offset=struct.unpack_from('<I',data,cursor+72+j*80+48)[0]
                    if section_offset:first_section=min(first_section,section_offset)
            cursor+=n
        if found:continue
        assert cursor==offset+32+cmdsize
        assert cursor+length<=offset+first_section, 'Insufficient existing header padding'
        assert data[cursor:cursor+length]==bytes(length), 'Header padding not empty'
        data[cursor:cursor+length]=command
        struct.pack_into('<II',data,offset+16,ncmds+1,cmdsize+length)
    path.write_bytes(data)
