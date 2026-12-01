// WWMI Tools: extra bones (bone copy / bone displacement) for the merged skeleton.
//
// Runs on the pooled skeleton buffers right after WWMI SkeletonMerger has merged the bones of
// the previous frame, and before those buffers are copied into the ones bound to vs-cb3/vs-cb4.
//
// Every bone of the merged skeleton is a global bone matrix stored as 3 float4 rows:
//     row0 = (m00, m01, m02, tx)
//     row1 = (m10, m11, m12, ty)
//     row2 = (m20, m21, m22, tz)
//
// For every entry of BoneCopy.buf the matrix of an extra bone (an index beyond the original
// skeleton range, i.e. `553 copy 67`) is rebuilt from the matrix of its copy source:
//     rotation    = source rotation
//     translation = source translation + offset - source rotation * offset
//
// Which is `translate(offset) * source * translate(-offset)`: the copied bone repeats the source
// deformation around its own position, so the swing origin is moved while the swing amplitude stays
// identical to the source chain (the bone chain is moved in edit mode, not in pose mode).
//
// Parent of an extra bone can be another extra bone (i.e. a copied bone chain attached to another
// bone). BoneCopy.buf is split into blocks of `BlockSize` entries, every block holds one bone chain
// sorted by the exporter so parents always come before their children: a thread processes one chain
// sequentially, and different chains are processed by different threads

Buffer<float3> BonePosition : register(t0);     // R32G32B32_FLOAT, offset from the copy source bone to this bone
Buffer<uint> BoneParent : register(t1);         // R32_UINT, parent bone index per index, 0xFFFF = no parent
Buffer<uint> BoneCopy : register(t2);           // R16G16_UINT, low = index, high = copy source, 0xFFFF = no source
RWBuffer<float4> MergedSkeleton : register(u6);  // R32G32B32A32_FLOAT, 3 float4 per bone

Texture1D<float4> IniParams : register(t120);

// Number of bone chains in BoneCopy.buf
#define BlockCount IniParams[1].x
// Number of entries per bone chain block
#define BlockSize IniParams[2].x
// Merged skeleton buffer holds 1024 bones
#define BoneIndexLimit 1024

static const float3x3 Identity3x3 = {1, 0, 0, 0, 1, 0, 0, 0, 1};


void LoadBone(uint bone_index, out float3x3 rotation, out float3 translation)
{
    uint offset = bone_index * 3;
    float4 row0 = MergedSkeleton[offset];
    float4 row1 = MergedSkeleton[offset + 1];
    float4 row2 = MergedSkeleton[offset + 2];
    rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    translation = float3(row0.w, row1.w, row2.w);
}

void StoreBone(uint bone_index, float3x3 rotation, float3 translation)
{
    uint offset = bone_index * 3;
    MergedSkeleton[offset] = float4(rotation[0], translation.x);
    MergedSkeleton[offset + 1] = float4(rotation[1], translation.y);
    MergedSkeleton[offset + 2] = float4(rotation[2], translation.z);
}

[numthreads(64, 1, 1)]
void main(uint3 thread_id : SV_DispatchThreadID)
{
    // Every thread processes one bone chain of `BlockSize` entries. A compute shader can't order
    // threads within a dispatch, but bones of one chain are ordered parent first by the exporter,
    // and chains are independent from each other, so they can be processed in parallel
    uint block_id = thread_id.x;
    if (block_id >= (uint)BlockCount)
    {
        return;
    }

    uint block_base = block_id * (uint)BlockSize;
    for (uint offset = 0; offset < (uint)BlockSize; offset++)
    {
        uint packed_entry = BoneCopy[block_base + offset];
        uint bone_index = packed_entry & 0xFFFF;
        uint source_index = packed_entry >> 16;
        if (bone_index >= BoneIndexLimit)
        {
            continue;
        }

        float3x3 rotation = Identity3x3;
        float3 translation = float3(0, 0, 0);

        if (source_index < BoneIndexLimit)
        {
            // The bone repeats the deformation of its copy source around its own position (moving the
            // bone in edit mode in Blender terms), so the swing origin is moved while the swing
            // amplitude stays exactly the same as the source chain
            LoadBone(source_index, rotation, translation);
            float3 offset = BonePosition[bone_index];
            translation += offset - mul(rotation, offset);
        }
        else
        {
            // No copy source: the bone just repeats the deformation of its parent
            uint parent_index = BoneParent[bone_index];
            if (parent_index < BoneIndexLimit)
            {
                LoadBone(parent_index, rotation, translation);
            }
        }

        StoreBone(bone_index, rotation, translation);

        // Make the store visible to the next iterations, which can read this bone as their parent
        DeviceMemoryBarrier();
    }
}
