// Regenerate all desktop formats from the chosen B2 artwork. Requires sharp and macOS iconutil.
const {join, resolve} = require('node:path')
const {mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync, readdirSync, copyFileSync} = require('node:fs')
const {execFileSync}=require('node:child_process')
const assert=require('node:assert/strict')
const sharp=require('sharp')
const root=resolve(__dirname,'../../..')
const dst=join(root,'output/brand-rc6')
const source=join(__dirname,'FlowRing.svg')
async function png(width){
  const image=await sharp(source,{density:216}).resize(width,width).png().toBuffer()
  const meta=await sharp(image).metadata()
  assert(meta.width===width && meta.height===width && meta.hasAlpha)
  return image
}
async function build(){
 mkdirSync(dst,{recursive:true})
 const temp=mkdtempSync(join(dst,'.export-'))
 try{
  const set=join(temp,'AppIcon.iconset')
  mkdirSync(set)
  const renders=new Map()
  for (const width of [16,20,24,32,40,48,64,96,128,256,512,1024]) renders.set(width,await png(width))
  for(const size of [16,32,128,256,512]) for(const scale of [1,2]){
    writeFileSync(join(set,`icon_${size}x${size}${scale===2?'@2x':''}.png`),renders.get(size*scale))
  }
  const icns=join(temp,'AppIcon.icns'),readback=join(temp,'Verify.iconset')
  execFileSync('/usr/bin/iconutil',['-c','icns','-o',icns,set])
  execFileSync('/usr/bin/iconutil',['-c','iconset','-o',readback,icns])
  assert.equal(readdirSync(readback).filter(x=>x.endsWith('.png')).length,10)
  for(const file of readdirSync(set)){
    const meta=await sharp(join(readback,file)).metadata()
    assert.equal(meta.width,(await sharp(join(set,file)).metadata()).width)
  }
  const sizes=[16,20,24,32,40,48,64,96,128,256]
  const hdr=Buffer.alloc(6+sizes.length*16)
  hdr.writeUInt16LE(1,2);hdr.writeUInt16LE(sizes.length,4)
  let offset=hdr.length
  sizes.forEach((side,i)=>{
    const start=6+i*16, n=renders.get(side).length
    hdr[start]=hdr[start+1]=side%256
    hdr.writeUInt16LE(1,start+4); hdr.writeUInt16LE(32,start+6)
    hdr.writeUInt32LE(n,start+8); hdr.writeUInt32LE(offset,start+12)
    offset+=n
  })
  const ico=Buffer.concat([hdr,...sizes.map(x=>renders.get(x))])
  assert.equal(ico.length,offset)
  for(const [i,side] of sizes.entries()){
    const start=6+i*16, pos=ico.readUInt32LE(start+12)
    assert.equal((await sharp(ico.subarray(pos,pos+ico.readUInt32LE(start+8))).metadata()).width,side)
  }
  copyFileSync(icns, join(__dirname,'AppIcon.icns'))
  writeFileSync(join(__dirname,'network-scenes-icon.png'),renders.get(1024))
  writeFileSync(join(root,'windows/Luoshu/Assets/AppIcon.ico'),ico)
  for(const file of ['Brand.md','FlowRing.svg','MenuBar.svg','AppIcon.icns','network-scenes-icon.png'])copyFileSync(join(__dirname,file),join(dst,file))
  writeFileSync(join(dst,'AppIcon.ico'),ico)
  for(const size of [16,32,64,128,256,512])writeFileSync(join(dst,'icon-'+size+'.png'),renders.get(size))
  console.log('PASS 10 macOS representations and 10 Windows ICO entries checked, transparent PNGs from B2 master')
 }finally{rmSync(temp,{recursive:true,force:true})}
}
build().catch(e=>{console.error(e);process.exitCode=1})
