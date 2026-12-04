"""Fast, HDR-safe screen capture for PipStream (Windows Desktop Duplication).

GDI's BitBlt takes ~25 ms for a 1080p screen. Desktop Duplication hands over
the GPU's copy of the screen in about a millisecond, but its usual 8-bit
form is wrong on a Windows HDR display: SDR content comes out brightened and
the bright half clipped. So this asks for 16-bit float frames (scRGB, linear
light: 1.0 = 80 nits), which hold the whole desktop on HDR and SDR displays
alike, then:

  * shrinks them on the GPU: the frame is copied into a texture with
    mipmaps and Direct3D's GenerateMips halves it level by level (a box
    filter, averaging in linear light, which is the right way to shrink), so
    only a level near PipStream's 480x320 is copied back to the PC;
  * converts that small image to 8-bit sRGB: divide by the brightness SDR
    content is shown at (found by comparing with one GDI grab, so it also
    follows the Windows "SDR content brightness" slider), clip, apply the
    sRGB curve.

Uses comtypes, and the DXGI interface definitions from the dxcam package.
"""
import ctypes
import ctypes.wintypes as wt

import numpy as np
import comtypes
from comtypes import GUID, STDMETHOD, IUnknown

from dxcam._libs.dxgi import (DXGI_OUTDUPL_FRAME_INFO, DXGI_OUTPUT_DESC,
                              IDXGIAdapter1, IDXGIFactory1, IDXGIOutput,
                              IDXGIOutput5, IDXGIOutputDuplication,
                              IDXGIResource)
from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC, ID3D11DeviceChild,
                               ID3D11Texture2D)

DXGI_FORMAT_R16G16B16A16_FLOAT = 10
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_BIND_RENDER_TARGET = 0x20
D3D11_RESOURCE_MISC_GENERATE_MIPS = 0x1
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
MIP_LEVELS = 4                       # full size, 1/2, 1/4, 1/8


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", wt.UINT),
                ("DepthPitch", wt.UINT)]


class ID3D11ShaderResourceView(ID3D11DeviceChild):
    _iid_ = GUID("{b0e06fe0-8192-4e1a-b1ca-36d7414710b2}")
    _methods_ = [STDMETHOD(None, "GetResource"), STDMETHOD(None, "GetDesc")]


_VP = ctypes.c_void_p


def _context_methods():
    # ID3D11DeviceContext vtable, in order; argument types only where used.
    names = ["VSSetConstantBuffers", "PSSetShaderResources", "PSSetShader",
             "PSSetSamplers", "VSSetShader", "DrawIndexed", "Draw", "Map",
             "Unmap", "PSSetConstantBuffers", "IASetInputLayout",
             "IASetVertexBuffers", "IASetIndexBuffer", "DrawIndexedInstanced",
             "DrawInstanced", "GSSetConstantBuffers", "GSSetShader",
             "IASetPrimitiveTopology", "VSSetShaderResources", "VSSetSamplers",
             "Begin", "End", "GetData", "SetPredication", "GSSetShaderResources",
             "GSSetSamplers", "OMSetRenderTargets",
             "OMSetRenderTargetsAndUnorderedAccessViews", "OMSetBlendState",
             "OMSetDepthStencilState", "SOSetTargets", "DrawAuto",
             "DrawIndexedInstancedIndirect", "DrawInstancedIndirect", "Dispatch",
             "DispatchIndirect", "RSSetState", "RSSetViewports",
             "RSSetScissorRects", "CopySubresourceRegion", "CopyResource",
             "UpdateSubresource", "CopyStructureCount", "ClearRenderTargetView",
             "ClearUnorderedAccessViewUint", "ClearUnorderedAccessViewFloat",
             "ClearDepthStencilView", "GenerateMips"]
    args = {
        "Map": (ctypes.HRESULT, [_VP, wt.UINT, wt.UINT, wt.UINT,
                                 ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE)]),
        "Unmap": (None, [_VP, wt.UINT]),
        "CopySubresourceRegion": (None, [_VP, wt.UINT, wt.UINT, wt.UINT, wt.UINT,
                                         _VP, wt.UINT, _VP]),
        "GenerateMips": (None, [_VP]),
    }
    return [STDMETHOD(*args[n][:1], n, args[n][1]) if n in args
            else STDMETHOD(None, n) for n in names]


class ID3D11DeviceContext(ID3D11DeviceChild):
    _iid_ = GUID("{c0bfa96c-e089-44fb-8eaf-26f8796190da}")
    _methods_ = _context_methods()


class ID3D11Device(IUnknown):
    _iid_ = GUID("{db6f6ddb-ac77-4e88-8253-819df9bbf140}")
    _methods_ = [
        STDMETHOD(ctypes.HRESULT, "CreateBuffer"),
        STDMETHOD(ctypes.HRESULT, "CreateTexture1D"),
        STDMETHOD(ctypes.HRESULT, "CreateTexture2D",
                  [ctypes.POINTER(D3D11_TEXTURE2D_DESC), _VP,
                   ctypes.POINTER(ctypes.POINTER(ID3D11Texture2D))]),
        STDMETHOD(ctypes.HRESULT, "CreateTexture3D"),
        STDMETHOD(ctypes.HRESULT, "CreateShaderResourceView",
                  [_VP, _VP, ctypes.POINTER(ctypes.POINTER(ID3D11ShaderResourceView))]),
    ]


_d3d11 = ctypes.windll.d3d11
_d3d11.D3D11CreateDevice.argtypes = [
    _VP, wt.UINT, _VP, wt.UINT, _VP, wt.UINT, wt.UINT,
    ctypes.POINTER(ctypes.POINTER(ID3D11Device)), ctypes.POINTER(wt.UINT),
    ctypes.POINTER(ctypes.POINTER(ID3D11DeviceContext))]
_d3d11.D3D11CreateDevice.restype = ctypes.HRESULT
_dxgi = ctypes.windll.dxgi
_dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(_VP)]
_dxgi.CreateDXGIFactory1.restype = ctypes.HRESULT


def _vp(p):
    return ctypes.cast(p, _VP)


# 8-bit sRGB <-> linear lookups
_SRGB_IN = np.arange(256) / 255.0
SRGB_TO_LIN = np.where(_SRGB_IN <= 0.04045, _SRGB_IN / 12.92,
                       ((_SRGB_IN + 0.055) / 1.055) ** 2.4).astype(np.float32)
_LIN = np.linspace(0, 1, 4096)
LIN_TO_SRGB = np.clip(np.rint(255 * np.where(
    _LIN <= 0.0031308, 12.92 * _LIN, 1.055 * _LIN ** (1 / 2.4) - 0.055)),
    0, 255).astype(np.uint8)


class Output:
    """One monitor: its duplication, a mipmapped float texture and one
    CPU-readable staging texture per mip level."""

    def __init__(self, dev, ctx, output, desc):
        self.dev, self.ctx = dev, ctx
        r = desc.DesktopCoordinates
        self.rect = (r.left, r.top, r.right, r.bottom)
        self.rotated = desc.Rotation not in (0, 1)   # unspecified/identity only
        o5 = output.QueryInterface(IDXGIOutput5)
        self.dup = ctypes.POINTER(IDXGIOutputDuplication)()
        fmts = (wt.UINT * 1)(DXGI_FORMAT_R16G16B16A16_FLOAT)
        o5.DuplicateOutput1(_vp(dev), 0, 1, fmts, ctypes.byref(self.dup))
        self.mip = self.srv = None
        self.size = None
        self.stage = {}
        self.frames = {}        # mip level -> last (h, w, 4) float16 image
        self.serial = 0         # bumped on each new desktop image
        self.scale = None       # scRGB value -> SDR linear (calibrated)

    def _textures(self, w, h):
        d = D3D11_TEXTURE2D_DESC()
        d.Width, d.Height, d.MipLevels, d.ArraySize = w, h, MIP_LEVELS, 1
        d.Format = DXGI_FORMAT_R16G16B16A16_FLOAT
        d.SampleDesc.Count = 1
        d.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET
        d.MiscFlags = D3D11_RESOURCE_MISC_GENERATE_MIPS
        self.mip = ctypes.POINTER(ID3D11Texture2D)()
        self.dev.CreateTexture2D(ctypes.byref(d), None, ctypes.byref(self.mip))
        self.srv = ctypes.POINTER(ID3D11ShaderResourceView)()
        self.dev.CreateShaderResourceView(_vp(self.mip), None, ctypes.byref(self.srv))
        self.size = (w, h)
        self.stage = {}
        self.frames = {}

    def _staging(self, k):
        s = self.stage.get(k)
        if s is None:
            w, h = self.size
            d = D3D11_TEXTURE2D_DESC()
            d.Width, d.Height = max(1, w >> k), max(1, h >> k)
            d.MipLevels = d.ArraySize = 1
            d.Format = DXGI_FORMAT_R16G16B16A16_FLOAT
            d.SampleDesc.Count = 1
            d.Usage = D3D11_USAGE_STAGING
            d.CPUAccessFlags = D3D11_CPU_ACCESS_READ
            s = ctypes.POINTER(ID3D11Texture2D)()
            self.dev.CreateTexture2D(ctypes.byref(d), None, ctypes.byref(s))
            self.stage[k] = s
        return s

    def update(self):
        """Takes the newest desktop image into the mip texture, if there is
        one. Returns True if the picture changed."""
        info = DXGI_OUTDUPL_FRAME_INFO()
        res = ctypes.POINTER(IDXGIResource)()
        try:
            self.dup.AcquireNextFrame(0, ctypes.byref(info), ctypes.byref(res))
        except comtypes.COMError as e:
            if (e.hresult & 0xFFFFFFFF) == DXGI_ERROR_WAIT_TIMEOUT:
                return False
            raise
        try:
            if not info.LastPresentTime:
                return False                 # only the mouse pointer moved
            tex = res.QueryInterface(ID3D11Texture2D)
            d = D3D11_TEXTURE2D_DESC()
            tex.GetDesc(ctypes.byref(d))
            if d.Format != DXGI_FORMAT_R16G16B16A16_FLOAT:
                raise OSError("duplication format %d, not float16" % d.Format)
            if self.size != (d.Width, d.Height):
                self._textures(d.Width, d.Height)
            self.ctx.CopySubresourceRegion(_vp(self.mip), 0, 0, 0, 0, _vp(tex), 0, None)
        finally:
            self.dup.ReleaseFrame()
        self.ctx.GenerateMips(_vp(self.srv))
        self.frames = {}
        self.serial += 1
        return True

    def level(self, k):
        """The whole desktop at mip level k, (h, w, 4) float16 scRGB."""
        f = self.frames.get(k)
        if f is not None or self.mip is None:
            return f
        st = self._staging(k)
        w, h = max(1, self.size[0] >> k), max(1, self.size[1] >> k)
        self.ctx.CopySubresourceRegion(_vp(st), 0, 0, 0, 0, _vp(self.mip), k, None)
        m = D3D11_MAPPED_SUBRESOURCE()
        self.ctx.Map(_vp(st), 0, D3D11_MAP_READ, 0, ctypes.byref(m))
        try:
            buf = (ctypes.c_uint16 * (m.RowPitch // 2 * h)).from_address(m.pData)
            f = np.frombuffer(buf, np.float16).reshape(h, m.RowPitch // 8, 4)[:, :w].copy()
        finally:
            self.ctx.Unmap(_vp(st), 0)
        self.frames[k] = f
        return f


class HdrCapture:
    """All monitors. grab() returns an 8-bit RGB array of a desktop
    rectangle, shrunk 2^k times on the GPU."""

    def __init__(self):
        self.outputs = []
        fac = _VP()
        _dxgi.CreateDXGIFactory1(ctypes.byref(IDXGIFactory1._iid_), ctypes.byref(fac))
        self.factory = ctypes.cast(fac, ctypes.POINTER(IDXGIFactory1))
        i = 0
        while True:
            ad = ctypes.POINTER(IDXGIAdapter1)()
            try:
                self.factory.EnumAdapters1(i, ctypes.byref(ad))
            except comtypes.COMError:
                break
            i += 1
            outs = []
            j = 0
            while True:
                o = ctypes.POINTER(IDXGIOutput)()
                try:
                    ad.EnumOutputs(j, ctypes.byref(o))
                except comtypes.COMError:
                    break
                j += 1
                desc = DXGI_OUTPUT_DESC()
                o.GetDesc(ctypes.byref(desc))
                if desc.AttachedToDesktop:
                    outs.append((o, desc))
            if not outs:
                continue
            dev = ctypes.POINTER(ID3D11Device)()
            ctx = ctypes.POINTER(ID3D11DeviceContext)()
            fl = wt.UINT()
            # driver type UNKNOWN (an adapter is given), BGRA support
            _d3d11.D3D11CreateDevice(_vp(ad), 0, None, 0x20, None, 0, 7,
                                     ctypes.byref(dev), ctypes.byref(fl),
                                     ctypes.byref(ctx))
            for o, desc in outs:
                self.outputs.append(Output(dev, ctx, o, desc))
        if not self.outputs:
            raise OSError("no monitors to duplicate")

    def find(self, l, t, w, h):
        for o in self.outputs:
            ol, ot, orr, ob = o.rect
            if ol <= l and ot <= t and l + w <= orr and t + h <= ob and not o.rotated:
                return o
        return None

    _luts = {}

    @classmethod
    def to_srgb8(cls, f, scale):
        """float16 scRGB (h, w, 4+) -> (h, w, 3) uint8 sRGB: one lookup per
        value, through a table over every float16 bit pattern."""
        lut = cls._luts.get(scale)
        if lut is None:
            v = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float32)
            with np.errstate(invalid="ignore", over="ignore"):
                v = np.nan_to_num(v * scale, nan=0.0, posinf=1.0, neginf=0.0)
            lut = LIN_TO_SRGB[np.clip(v * 4095, 0, 4095).astype(np.int32)]
            cls._luts = {scale: lut}
        return lut[f[..., :3].view(np.uint16)]

    @staticmethod
    def crop(o, l, t, w, h, k):
        ol, ot = o.rect[0], o.rect[1]
        f = o.level(k)
        x0, y0 = (l - ol) >> k, (t - ot) >> k
        x1, y1 = max(x0 + 1, (l - ol + w) >> k), max(y0 + 1, (t - ot + h) >> k)
        return f[y0:y1, x0:x1]

    @staticmethod
    def calibrate(f, gdi_rgb, k):
        """Scale from scRGB to SDR linear, from one GDI grab of the same
        area (gdi_rgb, full size): the GDI picture is box-averaged in linear
        light down to mip level k and compared value by value."""
        n = 1 << k
        h, w = f.shape[:2]
        g = SRGB_TO_LIN[np.asarray(gdi_rgb)[:h * n, :w * n]]
        g = g.reshape(h, n, w, n, 3).mean((1, 3))
        v = f[..., :3].astype(np.float32)
        m = (v > 0.02) & (g > 0.05) & (g < 0.9)
        if m.sum() < 500:
            return None
        return float(np.median(g[m] / v[m]))
