// WWMI Tools: extra bones (bone copy) for the merged skeleton.
//
// Runs on the pooled skeleton buffers right after WWMI SkeletonMerger has merged the bones of the
// previous frame, and before those buffers are copied into the ones bound to vs-cb3/vs-cb4.
//
// Every bone of the merged skeleton is a deformation matrix (`global * inverse bind`, identity at
// bind pose) stored as 3 float4 rows:
//     row0 = (m00, m01, m02, tx)
//     row1 = (m10, m11, m12, ty)
//     row2 = (m20, m21, m22, tz)
//
// An extra bone (an index beyond the original skeleton range, i.e. `553 copy 67`) repeats the motion
// of its copy source around its own rest transform. Repeating a motion in another rest frame is an
// affine conjugation:
//     deformation' = S * deformation * S^-1,  S = rest(target bone) * rest(source bone)^-1
//
// The rest transforms come from the modified skeleton (BoneMatrixTarget), so the copy stays correct
// when the source bone itself was moved in the modified skeleton (BoneMove.hlsl runs before this one).
// For a bone that was only displaced, S is a pure translation and the result is the well known
// `translate(d) * deformation * translate(-d)`.
//
// Entries of BoneCopy.buf are independent from each other, so every entry is processed by its own
// thread. BoneParent buffers are exported but not used yet (parent-to-child ordering between threads
// can't be guaranteed inside a single dispatch).

Buffer<float4> BoneMatrixTarget : register(t0); // R32G32B32A32_FLOAT, 3 float4 rows of rest transform per bone
Buffer<uint> BoneCopy : register(t1);           // R32_UINT, low 16 bits = index, high 16 bits = copy source
RWBuffer<float4> MergedSkeleton : register(u6); // R32G32B32A32_FLOAT, 3 float4 rows of deformation per bone

Texture1D<float4> IniParams : register(t120);

// Number of entries in BoneCopy.buf
#define EntryCount IniParams[1].x
// Merged skeleton buffer holds 1024 bones
#define BoneIndexLimit 1024

static const float3x3 Identity3x3 = {1, 0, 0, 0, 1, 0, 0, 0, 1};


struct AffineTransform
{
    float3x3 rotation;
    float3 translation;
};


AffineTransform LoadTransform(Buffer<float4> buffer, uint bone_index)
{
    uint offset = bone_index * 3;
    float4 row0 = buffer[offset];
    float4 row1 = buffer[offset + 1];
    float4 row2 = buffer[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

AffineTransform LoadBone(uint bone_index)
{
    uint offset = bone_index * 3;
    float4 row0 = MergedSkeleton[offset];
    float4 row1 = MergedSkeleton[offset + 1];
    float4 row2 = MergedSkeleton[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

void StoreBone(uint bone_index, AffineTransform transform)
{
    uint offset = bone_index * 3;
    MergedSkeleton[offset] = float4(transform.rotation[0], transform.translation.x);
    MergedSkeleton[offset + 1] = float4(transform.rotation[1], transform.translation.y);
    MergedSkeleton[offset + 2] = float4(transform.rotation[2], transform.translation.z);
}

AffineTransform Multiply(AffineTransform a, AffineTransform b)
{
    AffineTransform result;
    result.rotation = mul(a.rotation, b.rotation);
    result.translation = mul(a.rotation, b.translation) + a.translation;
    return result;
}

// Bone matrices may carry the skeleton scale, so a proper 3x3 inverse is used instead of assuming
// an orthonormal rotation
float3x3 InverseRotation(float3x3 rotation)
{
    float3 c0 = cross(rotation[1], rotation[2]);
    float3 c1 = cross(rotation[2], rotation[0]);
    float3 c2 = cross(rotation[0], rotation[1]);
    float determinant = dot(rotation[0], c0);
    if (abs(determinant) < 1e-8)
    {
        // Bone data is missing, fall back to no rotation
        return Identity3x3;
    }
    return transpose(float3x3(c0, c1, c2)) / determinant;
}

AffineTransform Invert(AffineTransform transform)
{
    AffineTransform result;
    result.rotation = InverseRotation(transform.rotation);
    result.translation = -mul(result.rotation, transform.translation);
    return result;
}

// `frame * transform * frame^-1`, i.e. the given transform expressed in another rest frame
AffineTransform Conjugate(AffineTransform transform, AffineTransform frame)
{
    return Multiply(Multiply(frame, transform), Invert(frame));
}


[numthreads(64, 1, 1)]
void main(uint3 thread_id : SV_DispatchThreadID)
{
    // Every entry of BoneCopy.buf is an independent bone, so one thread per entry is enough
    uint entry_id = thread_id.x;
    if (entry_id >= (uint)EntryCount)
    {
        return;
    }

    uint packed_entry = BoneCopy[entry_id];
    uint bone_index = packed_entry & 0xFFFF;
    uint source_index = packed_entry >> 16;
    if (bone_index >= BoneIndexLimit || source_index >= BoneIndexLimit)
    {
        return;
    }

    // Rest frame of the source bone re-expressed as the rest frame of the extra bone
    AffineTransform frame = Multiply(LoadTransform(BoneMatrixTarget, bone_index),
                                     Invert(LoadTransform(BoneMatrixTarget, source_index)));

    StoreBone(bone_index, Conjugate(LoadBone(source_index), frame));
}
