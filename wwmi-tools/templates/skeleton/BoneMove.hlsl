// WWMI Tools: bones modified in the modified skeleton (bone displacement of original bones).
//
// Runs on the pooled skeleton buffers right after WWMI SkeletonMerger has merged the bones of the
// previous frame, and before the extra bone copies (BoneCopy.hlsl), so a copied bone always picks up
// the already modified motion of its source bone.
//
// Every bone of the merged skeleton is an accumulated deformation matrix (`global * inverse bind`,
// identity at bind pose) stored as 3 float4 rows:
//     row0 = (m00, m01, m02, tx)
//     row1 = (m10, m11, m12, ty)
//     row2 = (m20, m21, m22, tz)
//
// An accumulated deformation is decomposed into the parent accumulated deformation and the bone
// single deformation:
//     deformation = parent_deformation * single_deformation
//     single_deformation = parent_deformation^-1 * deformation
// When a bone rest transform differs in the modified skeleton, only its single deformation is
// re-expressed in its new rest frame, then the accumulated deformation is rebuilt from the target
// parent accumulated deformation:
//     single' = S * single * S^-1,  S = rest(target) * rest(origin)^-1
//     deformation' = parent_deformation' * single'
// Processing bones parent-to-child keeps `parent_deformation'` correct even when parent and child
// transforms differ: a common translation cancels out, an inconsistent transform does not.
//
// The in-place update is done in two passes over entries sorted parent first:
//   1. Reverse order decomposes original accumulated deformations while parent slots are still
//      original, and stores the target single deformation into each bone slot.
//   2. Forward order accumulates target single deformations from the already rebuilt target parent
//      accumulated deformation.
//
// In Blender terms bones are moved in edit mode, not in pose mode: the swing origin moves while the
// swing amplitude stays the same.

Buffer<float4> BoneMatrixOrigin : register(t0); // R32G32B32A32_FLOAT, rest transform of the original skeleton
Buffer<float4> BoneMatrixTarget : register(t1); // R32G32B32A32_FLOAT, rest transform of the modified skeleton
Buffer<uint> BoneMove : register(t2);           // R32_UINT, low 16 bits = index, high 16 bits = source (= index)
Buffer<uint> BoneParentOrigin : register(t3);   // R32_UINT, parent index inside the original skeleton
Buffer<uint> BoneParentTarget : register(t4);   // R32_UINT, parent index inside the modified skeleton
RWBuffer<float4> MergedSkeleton : register(u6); // R32G32B32A32_FLOAT, 3 float4 rows of deformation per bone

Texture1D<float4> IniParams : register(t120);

// Number of entries in BoneMove.buf
#define EntryCount IniParams[1].x
// Number of original bones present in the merged skeleton buffer
#define OriginalBoneCount IniParams[2].x
// Merged skeleton buffer holds 1024 bones
#define BoneIndexLimit 1024

static const float3x3 Identity3x3 = {1, 0, 0, 0, 1, 0, 0, 0, 1};


struct AffineTransform
{
    float3x3 rotation;
    float3 translation;
};


AffineTransform IdentityTransform()
{
    AffineTransform transform;
    transform.rotation = Identity3x3;
    transform.translation = float3(0, 0, 0);
    return transform;
}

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


[numthreads(1, 1, 1)]
void main(uint3 thread_id : SV_DispatchThreadID)
{
    uint entry_count = (uint)EntryCount;
    uint original_bone_count = (uint)OriginalBoneCount;

    // Pass 1: children before parents. Parent slots still hold original accumulated deformations,
    // so every bone can be decomposed into its parent accumulated deformation and its single one.
    for (uint i = 0; i < entry_count; i++)
    {
        uint entry_id = entry_count - 1 - i;
        uint packed_entry = BoneMove[entry_id];
        uint bone_index = packed_entry & 0xFFFF;
        if (bone_index >= BoneIndexLimit)
        {
            continue;
        }

        AffineTransform deformation = LoadBone(bone_index);
        uint parent_origin = BoneParentOrigin[bone_index];
        AffineTransform parent_deformation = IdentityTransform();
        if (parent_origin < original_bone_count && parent_origin < BoneIndexLimit)
        {
            parent_deformation = LoadBone(parent_origin);
        }
        AffineTransform single_deformation = Multiply(Invert(parent_deformation), deformation);

        // Rest frame of the original bone re-expressed as the rest frame of the modified bone
        AffineTransform frame = Multiply(LoadTransform(BoneMatrixTarget, bone_index),
                                         Invert(LoadTransform(BoneMatrixOrigin, bone_index)));
        StoreBone(bone_index, Conjugate(single_deformation, frame));
        DeviceMemoryBarrier();
    }

    // Pass 2: parents before children. Rebuild accumulated deformations from the target parent
    // accumulated deformation and the target single deformation computed in pass 1.
    for (uint entry_id = 0; entry_id < entry_count; entry_id++)
    {
        uint packed_entry = BoneMove[entry_id];
        uint bone_index = packed_entry & 0xFFFF;
        if (bone_index >= BoneIndexLimit)
        {
            continue;
        }

        AffineTransform single_deformation = LoadBone(bone_index);
        uint parent_target = BoneParentTarget[bone_index];
        AffineTransform parent_deformation = IdentityTransform();
        if (parent_target < original_bone_count && parent_target < BoneIndexLimit)
        {
            parent_deformation = LoadBone(parent_target);
        }
        StoreBone(bone_index, Multiply(parent_deformation, single_deformation));
        DeviceMemoryBarrier();
    }
}
