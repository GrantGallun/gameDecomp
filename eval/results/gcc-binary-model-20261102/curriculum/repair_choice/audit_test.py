"""Independent audit primitives, without model loading or compiler starts."""
import random
import struct
from pathlib import Path
import pytest
from audit import edit_distance, elf_code, applied


def dynamic_distance(a,b):
    previous=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        current=[i]
        for j,y in enumerate(b,1):
            current.append(min(previous[j]+1,current[j-1]+1,previous[j-1]+(x!=y)))
        previous=current
    return previous[-1]


def test_bit_distance_matches_independent_dynamic_program():
    rng=random.Random(98401)
    for _ in range(2000):
        a=bytes(rng.randrange(5) for _ in range(rng.randrange(25)))
        b=bytes(rng.randrange(5) for _ in range(rng.randrange(25)))
        assert edit_distance(a,b)==dynamic_distance(a,b)


@pytest.mark.parametrize('order,encoding',[('>',2),('<',1)])
def test_independent_elf_symbol_reader_preserves_extent(tmp_path,order,encoding):
    data=bytearray(512)
    data[:16]=b'\x7fELF\x01'+bytes([encoding])+bytes(10)
    struct.pack_into(order+'HHIIIIIHHHHHH',data,16,2,8,1,0,0,128,0,52,0,0,40,4,0)
    text=(0,1,6,0x80000000,320,8,0,0,4,0)
    names=(0,3,0,0,340,3,0,0,1,0)
    symbols=(0,2,0,0,360,32,2,0,4,16)
    for i,section in enumerate([(0,)*10,text,names,symbols]):
        struct.pack_into(order+'10I',data,128+40*i,*section)
    data[320:328]=b'ABCDEFGH'
    data[340:343]=b'\0f\0'
    struct.pack_into(order+'IIIBBH',data,376,1,0x80000002,4,0x12,0,1)
    file=tmp_path/'sample.elf';file.write_bytes(data)
    assert elf_code(str(file),'f')==(0x80000002,b'CDEF')


def test_audit_apply_rejects_boolean_or_stale_span():
    edit=dict(start=1,end=2,before='b',after='X')
    assert applied('abc',edit)=='aXc'
    for bad in (dict(edit,start=True),dict(edit,before='c')):
        with pytest.raises(ValueError):applied('abc',bad)
